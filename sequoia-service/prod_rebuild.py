#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""prod_rebuild — 生产库全量重抓【唯一执行入口】（§8.9 第①步，方案 R4）。

本文件是 docs/生产库全量重建执行方案.md（R4，sha f8304522…）的代码落地。
它与 `rebuild_daily.py` 的关系是【物理分离】：

  * `rebuild_daily.py` 保持"只能隔离库"语义（assert_isolated_db 原样保留），
    隔离测试对它的断言零回归；
  * 本文件是**显式的、审计过的生产入口**：四把锁齐备才放行，任何写盘前先写
    START 审计；绝不调用/修改 assert_isolated_db，绝不 import 它的写盘函数
    （write_pair / create_tables / DDL_RAW / DDL_ADJ / rename_legacy_sql），
    只复用两个无写盘副作用的纯函数 `fetch_pair` / `audit_multiplicative`。

四把锁（§1.3，缺一即 fail-closed、进程状态零改变）：
  1. 显式 --i-know-prod（不可缩写、不可默认 true）；
  2. confirm_prod_write([PROD_DB, 两表路径], prog="prod_rebuild", yes=args.yes)；
  3. 环境变量 SEQUOIA_PROD_REBUILD=1（专用变量，不复用测试逃生阀）；
  4. append-only 审计账本，任何写盘之前先写 START（lock_id 贯穿全程）。

写盘目标（§1.5，R2 致命漏洞 1）：`write_pair_to(conn, pair, *, table_raw,
table_adj)` 两个目标由调用方显式注入，函数体内无模块级表名常量；阶段 A 写
影子表 stock_daily_raw_new / stock_daily_adj，旧 stock_daily 一个字节不动；
阶段 B 单事务三步 ALTER。所有 SQL 用 %s 注入表名，裸 stock_daily 绝不出现在
写盘 SQL 字符串里（由 tests/test_prod_rebind_targets.py AST 断言钉死）。

金额列固定 `turnover`（与生产库及 factor_panel.load_ohlcv / check_panel /
server 一致；值取 baostock 真实 amount，是语义变更而非仅改名，见方案 §2.5）。

用法（本批只做隔离演练，真实生产执行需 team-lead 复核放行）：
  python prod_rebuild.py --i-know-prod --yes --phase a --symbols 600066,...
  python prod_rebuild.py --i-know-prod --yes --phase b
  python prod_rebuild.py --i-know-prod --yes --rollback
  python prod_rebuild.py --i-know-prod --yes --pause-scheduler
  python prod_rebuild.py --i-know-prod --yes --resume-scheduler
"""
from __future__ import annotations

import argparse
import base64
import datetime as _dt
import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
PROD_DB = os.path.join(HERE, "data", "sequoia_v2.db")

# 写生产声明（供 tests/isolation_scan.py 默认拒绝校验；理由必须说明"为何不能隔离"）。
__WRITE_PROD__ = (
    ("main", "PROD_DB",
     "生产库全量重抓执行入口：按设计重写生产 stock_daily/stock_daily_adj/"
     "stock_daily_legacy_qfq 三表，无 --db 形参、不在 pipeline 调用图内；"
     "四把锁（--i-know-prod + --yes + SEQUOIA_PROD_REBUILD=1 + 审计 START）"
     "齐备后才放行，按设计写生产"),
    ("main", "_resolve_paths",
     "审计账本/进度/差异报告/额度/调度配置必须从 PROD_DB 所在目录派生，"
     "生产时即 data/；按设计写生产 data/ 才能跨会话留痕与断点续跑"),
)

# 表名常量：仅用于编排层传给注入函数，写盘函数体内不引用这些常量。
TABLE_LIVE = "stock_daily"                 # 旧 qfq 表（阶段 B 前）/ 新 raw 表（阶段 B 后）
TABLE_RAW_NEW = "stock_daily_raw_new"      # 阶段 A raw 影子表
TABLE_ADJ = "stock_daily_adj"              # 阶段 A hfq 影子表（阶段 B 后就位）
TABLE_LEGACY = "stock_daily_legacy_qfq"    # 旧 qfq 表留证（阶段 B 后）

ENV_PROD = "SEQUOIA_PROD_REBUILD"
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_bs_code_cache: Dict[str, str] = {}


# ────────────────────────────────────────────────────────────
# 纯工具
# ────────────────────────────────────────────────────────────
def _safe_ident(name: str) -> str:
    """校验 SQL 标识符，防注入；非法直接抛错（fail-closed）。"""
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise ValueError("非法 SQL 标识符：%r" % (name,))
    return name


def _iso_now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_user() -> str:
    try:
        out = subprocess.check_output(["git", "config", "user.name"],
                                      stderr=subprocess.DEVNULL, timeout=5)
        return out.decode("utf-8", "replace").strip()
    except Exception:
        return os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"


def _git_commit() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "HEAD"],
                                      stderr=subprocess.DEVNULL, timeout=5)
        return out.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def _bs_code(symbol: str) -> str:
    """6 位纯代码 → baostock 码（与 rebuild_daily._bs_code 同口径，避免依赖私有函数）。"""
    if symbol in _bs_code_cache:
        return _bs_code_cache[symbol]
    code = ("sh." + symbol) if symbol.startswith(("60", "68", "9")) else ("sz." + symbol)
    _bs_code_cache[symbol] = code
    return code


def _atomic_write_json(path: str, payload: Any) -> None:
    """原子写 JSON（tmp + os.replace）。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _resolve_paths(db: Optional[str] = None) -> Dict[str, str]:
    """所有产物路径从 db 所在目录派生。

    生产时 db=data/sequoia_v2.db → 产物落 data/；哨兵演练把 PROD_DB 指向
    临时库 → 产物自动落临时库目录，绝不写生产 data/。审计记录的 db 字段取
    abspath(db)（真目标，不是写死字符串，见 V1-4）。
    """
    db_abs = os.path.abspath(db or PROD_DB)
    db_dir = os.path.dirname(db_abs)
    return {
        "db": db_abs,
        "db_dir": db_dir,
        "audit": os.path.join(db_dir, "prod_rebuild_audit.jsonl"),
        "progress": os.path.join(db_dir, "rebuild_progress.json"),
        "diff_report": os.path.join(db_dir, "rebuild_diff_report.json"),
        "quota": os.path.join(db_dir, "bs_quota_prod.json"),
        "scheduler_cfg": os.path.join(db_dir, "scheduler_config.json"),
    }


# ────────────────────────────────────────────────────────────
# 审计账本（append-only + fsync）
# ────────────────────────────────────────────────────────────
class AuditLedger:
    """append-only 审计账本；每行自带 ts / lock_id，可回答"谁何时对哪库做了什么"。"""

    def __init__(self, path: str, lock_id: str, db_abs: str,
                 operator: str, git_user: str, git_commit: str,
                 cmd: str, quota_path: str, symbols_planned: int) -> None:
        self.path = path
        self.lock_id = lock_id
        self.db_abs = db_abs
        self.operator = operator
        self.git_user = git_user
        self.git_commit = git_commit
        self.cmd = cmd
        self.quota_path = quota_path
        self.symbols_planned = symbols_planned
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)

    def append(self, event: str, **fields: Any) -> Dict[str, Any]:
        rec: Dict[str, Any] = {
            "ts": _iso_now(),
            "event": event,
            "lock_id": self.lock_id,
            "operator": self.operator,
            "git_user": self.git_user,
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "db": self.db_abs,
        }
        rec.update(fields)
        line = json.dumps(rec, ensure_ascii=False)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return rec

    def start(self) -> Dict[str, Any]:
        """任何写盘之前调用：写 START（本账本第一行即 START）。"""
        return self.append(
            "START", action="full_rebuild",
            tables=[TABLE_LIVE, TABLE_ADJ, TABLE_LEGACY],
            symbols_planned=self.symbols_planned,
            git_commit=self.git_commit, cmd=self.cmd,
            quota_path=self.quota_path,
        )

    @staticmethod
    def read_all(path: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            out.append(json.loads(line))
                        except ValueError:
                            continue
        except OSError:
            pass
        return out


# ────────────────────────────────────────────────────────────
# 四把锁：任何写盘之前调用，缺一即退出（V1-3）
# ────────────────────────────────────────────────────────────
def check_four_locks(args: argparse.Namespace, paths: Dict[str, str]) -> Tuple[bool, str]:
    """纯判定：三令牌齐备才返回 (True, "")。不写库、不写审计、不改进程状态。

    confirm_prod_write 只向 stderr 打印目标路径（非写盘），非交互缺 --yes 返回 False。
    """
    if not getattr(args, "i_know_prod", False):
        return False, "缺少显式标志 --i-know-prod（不可缩写、不可默认 true）"
    if os.environ.get(ENV_PROD) != "1":
        return False, "缺少环境变量 %s=1（专用变量，不复用测试逃生阀）" % ENV_PROD
    import io_bindings
    targets = [paths["db"],
               os.path.join(paths["db_dir"], TABLE_RAW_NEW),
               os.path.join(paths["db_dir"], TABLE_ADJ),
               os.path.join(paths["db_dir"], TABLE_LEGACY)]
    if not io_bindings.confirm_prod_write(targets, prog="prod_rebuild",
                                           yes=getattr(args, "yes", False)):
        return False, "二次确认未通过（非交互环境须显式 --yes）"
    return True, ""


# ────────────────────────────────────────────────────────────
# 写盘函数：目标全部注入，函数体内无模块级表名常量（§1.5，AST 钉死）
# ────────────────────────────────────────────────────────────
def create_shadow_table(conn: sqlite3.Connection, *, table: str,
                        with_adj_factor: bool) -> None:
    """建影子表（DDL 形参化）；金额列固定 turnover。"""
    t = _safe_ident(table)
    extra = ", adjFactor REAL" if with_adj_factor else ""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS %s (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, "
        "volume REAL, turnover REAL%s, UNIQUE(symbol,date))" % (t, extra))


def write_pair_to(conn: sqlite3.Connection, pair: Dict[str, Any], *,
                  table_raw: str, table_adj: str) -> Dict[str, int]:
    """同批 bar 写入【注入的两张表】；调用方负责 BEGIN/COMMIT（同一事务防 half-written）。

    两口径都写真实成交额 turnover（值取 baostock 原始 amount，不随复权缩放）。
    表头用 %s 注入，函数体内没有任何模块级表名常量 —— AST 扫写盘点必绿。
    """
    tr, ta = _safe_ident(table_raw), _safe_ident(table_adj)
    symbol = pair["symbol"]
    adj_rows = [
        (symbol, b["date"], b["open"], b["high"], b["low"], b["close"],
         b["volume"], b["turnover"], b["adjFactor"])
        for b in pair["bars"]]
    raw_rows = [
        (symbol, b["date"], b["raw_open"], b["raw_high"], b["raw_low"],
         b["raw_close"], b["volume"], b["turnover"])
        for b in pair["bars"]]
    conn.executemany(
        "INSERT OR REPLACE INTO %s(symbol,date,open,high,low,close,volume,turnover,adjFactor) "
        "VALUES(?,?,?,?,?,?,?,?,?)" % ta, adj_rows)
    conn.executemany(
        "INSERT OR REPLACE INTO %s(symbol,date,open,high,low,close,volume,turnover) "
        "VALUES(?,?,?,?,?,?,?,?)" % tr, raw_rows)
    return {"adj": len(adj_rows), "raw": len(raw_rows)}


def resolve_fetch_window(conn: sqlite3.Connection, *,
                         start_arg: str = "", end_arg: str = "",
                         live_table: str = TABLE_LIVE) -> Tuple[str, str]:
    """解析抓取起止日（纯函数，可单测；真机 bug 2026-11-22 的修复点）。

    关键纪律（真机教训）：
      * CLI **不传 --start** 时，起点必须是旧表的 **MIN(date)**（全量最早日，实测
        2020-06-01），绝不能像旧代码那样退化成 end_date —— 那会让 start==end_date、
        每票只抓 1 行，把影子表灌成垃圾且断点续传会误判这些票"已完成"而永久跳过。
      * CLI **显式传 --start/--end** 时尊重显式值。
      * end_date 不传时取旧表 MAX(date)。
      * fail-closed：start >= end_date（起止同日/倒挂）是非法配置，直接抛 ValueError。

    Args:
        conn: 已打开的连接（读旧表 MIN/MAX）。
        start_arg: argparse 的 --start（未传为 ""）。
        end_arg: argparse 的 --end-date（未传为 ""）。
        live_table: 旧表名（默认 TABLE_LIVE）。

    Returns:
        (start, end_date) 两个 YYYY-MM-DD 字符串。

    Raises:
        ValueError: start >= end_date，或旧表无任何日期且未显式给定。
    """
    tbl = _safe_ident(live_table)
    if start_arg:
        start = str(start_arg)[:10]
    else:
        row = conn.execute("SELECT MIN(date) FROM %s" % tbl).fetchone()
        start = (str(row[0])[:10] if row and row[0] else "")
        if not start:
            raise ValueError("旧表 %s 无 MIN(date)，且未显式传 --start；拒绝用 end_date 兜底"
                             % live_table)
    if end_arg:
        end_date = str(end_arg)[:10]
    else:
        row = conn.execute("SELECT MAX(date) FROM %s" % tbl).fetchone()
        end_date = (str(row[0])[:10] if row and row[0] else "")
        if not end_date:
            raise ValueError("旧表 %s 无 MAX(date)，且未显式传 --end-date" % live_table)
    if start >= end_date:
        raise ValueError(
            "非法抓取窗口：start=%s >= end_date=%s（起止同日或倒挂会只抓1行）；"
            "请检查 --start/--end-date 或旧表日期覆盖" % (start, end_date))
    return start, end_date


def symbol_is_complete(conn: sqlite3.Connection, symbol: str, *,
                       table_raw: str, table_adj: str,
                       end_date: Optional[str], tolerance: int) -> bool:
    """真相源 = 影子表本身：两表同票行数相等，且 MAX(date) >= end_date - 容差。

    绝查影子表 stock_daily_raw_new，不查旧 stock_daily（旧表行数恰好相等会造成
    "配对完整"假象，R2 漏洞 1）。
    """
    tr, ta = _safe_ident(table_raw), _safe_ident(table_adj)
    row = conn.execute(
        "SELECT COUNT(*) FROM %s WHERE symbol=?" % ta, (symbol,)).fetchone()
    n_adj = int(row[0]) if row and row[0] else 0
    row = conn.execute(
        "SELECT COUNT(*) FROM %s WHERE symbol=?" % tr, (symbol,)).fetchone()
    n_raw = int(row[0]) if row and row[0] else 0
    if n_adj <= 0 or n_raw != n_adj:
        return False
    if end_date:
        row = conn.execute(
            "SELECT MAX(date) FROM %s WHERE symbol=?" % ta, (symbol,)).fetchone()
        max_date = row[0] if row else None
        if not max_date:
            return False
        try:
            end_d = _dt.date.fromisoformat(end_date)
            max_d = _dt.date.fromisoformat(str(max_date)[:10])
            if max_d < end_d - _dt.timedelta(days=int(tolerance)):
                return False
        except ValueError:
            return False
    return True


# ────────────────────────────────────────────────────────────
# 断点进度（加速用，与库不一致记 RECONCILE）
# ────────────────────────────────────────────────────────────
def load_progress(path: str) -> Dict[str, Any]:
    data = _read_json(path, None)
    if not isinstance(data, dict):
        return {}
    return data


def save_progress(path: str, *, lock_id: str, phase: str, total: int,
                  done: int, success: int, failed: int,
                  skipped_symbols: List[str], active_symbol: Optional[str],
                  done_symbols: Optional[List[str]] = None) -> None:
    """原子写进度账本。

    `done_symbols` 是 RECONCILE 的依据（§2.2）：恢复时用它对比影子表真相源，
    账本记 done 但库里没数据的票 → 记 RECONCILE、以库为准。
    """
    _atomic_write_json(path, {
        "lock_id": lock_id, "phase": phase, "total": int(total),
        "done": int(done), "success": int(success), "failed": int(failed),
        "skipped_symbols": list(skipped_symbols), "active_symbol": active_symbol,
        "done_symbols": list(done_symbols or []),
        "updated_at": _iso_now(),
    })


def reconcile_progress(progress: Dict[str, Any], ledger: AuditLedger,
                       truth_done_symbols: Set[str]) -> bool:
    """进度文件记 done 但库里没有 → 不一致，记 RECONCILE，返回 True 表示有 reconcile。"""
    declared = set(progress.get("done_symbols") or [])
    mismatch = sorted(declared - truth_done_symbols)
    if mismatch:
        ledger.append("RECONCILE", reason="progress 记 done 但影子表无数据（以库为准）",
                      symbols=mismatch[:50], n=len(mismatch))
        return True
    return False


# ────────────────────────────────────────────────────────────
# 完成判定 L1 / L2 / L3（R3 裁决，V3-6 必红必绿）
# ────────────────────────────────────────────────────────────
def verify_three_levels(*, raw_count: int, adj_count: int,
                        old_symbols: Iterable[str], new_symbols: Iterable[str],
                        skipped: Optional[Dict[str, str]] = None,
                        gap_decisions: Optional[Dict[str, str]] = None,
                        coverage: Optional[Dict[str, Dict[str, str]]] = None,
                        tolerance: int = 15,
                        tolerance_source: str = "bulk_backfill.SINCE_TOLERANCE_DAYS") -> Dict[str, Any]:
    """纯判定：L1 两影表行数相等；L2 缺失票逐票有结论；L3 gap>tol 逐票有结论。

    Args:
        raw_count/adj_count: 两影子表总行数（L1）。
        old_symbols/new_symbols: 旧表/新表 symbol 集合（L2 差集=缺失票）。
        skipped: {symbol: 理由} —— 缺失票二选一结论之一（人工确认跳过）。
        gap_decisions: {symbol: 结论} —— L3 日期缺口票的结论（确认正常/已补抓）。
        coverage: {symbol: {"new_max":..., "old_max":...}} —— L3 逐票日期覆盖；
                  缺失该票的 new_max/old_max 视为无缺口。
    Returns:
        {"ok": bool, "l1": {...}, "l2": {...}, "l3": {...}, "report": {...}}
        任一票"缺失但无 skipped 理由"或"gap>tol 但无 gap_decisions 结论"→ 该层 not ok。
    """
    skipped = skipped or {}
    gap_decisions = gap_decisions or {}
    coverage = coverage or {}

    # L1【硬判据】
    l1_ok = (int(raw_count) == int(adj_count)) and int(raw_count) > 0
    l1 = {"ok": bool(l1_ok), "raw_count": int(raw_count), "adj_count": int(adj_count)}

    # L2【缺失票逐票裁决，不许百分比放过】
    old_set = set(old_symbols)
    new_set = set(new_symbols)
    missing = sorted(old_set - new_set)
    undecided_missing = [s for s in missing if s not in skipped]
    l2_ok = len(undecided_missing) == 0
    l2 = {"ok": bool(l2_ok), "missing": [
        {"symbol": s, "conclusion": skipped.get(s, "未裁决"),
         "decided": s in skipped} for s in missing]}

    # L3【日期缺口：SINCE_TOLERANCE_DAYS，逐票结论】
    gap_rows: List[Dict[str, Any]] = []
    for sym in sorted(new_set & old_set):
        cov = coverage.get(sym) or {}
        nmax, omax = cov.get("new_max"), cov.get("old_max")
        if not nmax or not omax:
            continue
        try:
            gap_days = (_dt.date.fromisoformat(str(omax)[:10])
                        - _dt.date.fromisoformat(str(nmax)[:10])).days
        except ValueError:
            continue
        if gap_days > int(tolerance):
            gap_rows.append({
                "symbol": sym, "gap_days": int(gap_days),
                "new_max": str(nmax), "old_max": str(omax),
                "conclusion": gap_decisions.get(sym, "未裁决"),
                "decided": sym in gap_decisions})
    undecided_gap = [r["symbol"] for r in gap_rows if not r["decided"]]
    l3_ok = len(undecided_gap) == 0
    l3 = {"ok": bool(l3_ok), "tolerance_days": int(tolerance),
          "tolerance_source": tolerance_source, "gap_symbols": gap_rows}

    report = {"l1": l1, "l2": l2, "l3": l3,
              "generated_at": _iso_now(),
              "note": "放行=L1全过+L2每票有结论+L3每票有结论；不设百分比阈值、不强求新表=6577120"}
    ok = bool(l1_ok and l2_ok and l3_ok)
    return {"ok": ok, "l1": l1, "l2": l2, "l3": l3, "report": report}


def collect_verification_inputs(conn: sqlite3.Connection, *,
                                old_table: str, raw_table: str, adj_table: str,
                                skipped: Optional[Dict[str, str]] = None,
                                gap_decisions: Optional[Dict[str, str]] = None,
                                tolerance: int = 15) -> Dict[str, Any]:
    """从库读实际值喂给 verify_three_levels（DB 适配层，便于纯函数测试）。"""
    ot, rt, at = _safe_ident(old_table), _safe_ident(raw_table), _safe_ident(adj_table)
    raw_count = int(conn.execute("SELECT COUNT(*) FROM %s" % rt).fetchone()[0])
    adj_count = int(conn.execute("SELECT COUNT(*) FROM %s" % at).fetchone()[0])
    old_symbols = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM %s" % ot)}
    new_symbols = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM %s" % at)}
    coverage: Dict[str, Dict[str, str]] = {}
    for sym in new_symbols & old_symbols:
        nmax = conn.execute("SELECT MAX(date) FROM %s WHERE symbol=?" % at, (sym,)).fetchone()[0]
        omax = conn.execute("SELECT MAX(date) FROM %s WHERE symbol=?" % ot, (sym,)).fetchone()[0]
        if nmax and omax:
            coverage[sym] = {"new_max": str(nmax)[:10], "old_max": str(omax)[:10]}
    return {
        "raw_count": raw_count, "adj_count": adj_count,
        "old_symbols": old_symbols, "new_symbols": new_symbols,
        "skipped": skipped or {}, "gap_decisions": gap_decisions or {},
        "coverage": coverage, "tolerance": tolerance,
    }


# ────────────────────────────────────────────────────────────
# 阶段 B 单事务切换 / 回滚（V3-4 原子性元测试可注入失败）
# ────────────────────────────────────────────────────────────
def phase_b_switch(conn: sqlite3.Connection, ledger: Optional[AuditLedger] = None,
                   *, fail_at: int = 0,
                   live: str = TABLE_LIVE, raw_new: str = TABLE_RAW_NEW,
                   legacy: str = TABLE_LEGACY) -> bool:
    """单事务三步改名：旧→legacy、raw_new→live；adj 已就位无需改名。

    fail_at=2 注入"第二条 ALTER 失败"，用于 V3-4 原子性元测试：异常时 ROLLBACK，
    三表名回到事务前，旧表可读。返回 True=COMMIT 成功，False=已 ROLLBACK。
    """
    t_live, t_new, t_legacy = _safe_ident(live), _safe_ident(raw_new), _safe_ident(legacy)
    prior_fk = None
    try:
        row = conn.execute("PRAGMA foreign_keys").fetchone()
        prior_fk = row[0] if row else None
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ALTER TABLE %s RENAME TO %s" % (t_live, t_legacy))
        if fail_at == 2:
            raise RuntimeError("注入失败：第二条 ALTER 之前中断（V3-4 元测试）")
        conn.execute("ALTER TABLE %s RENAME TO %s" % (t_new, t_live))
        conn.execute("COMMIT")
        if ledger is not None:
            ledger.append("COMMIT_SWITCH", phase="b",
                          chain=[{"from": t_live, "to": t_legacy},
                                 {"from": t_new, "to": t_live}])
        return True
    except Exception as exc:                                   # noqa: BLE001
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if ledger is not None:
            ledger.append("ROLLBACK", reason="phase_b_switch 失败：%s" % str(exc)[:160])
        return False
    finally:
        if prior_fk is not None:
            try:
                conn.execute("PRAGMA foreign_keys=%s" % ("ON" if int(prior_fk) else "OFF"))
            except sqlite3.Error:
                pass


def rollback_switch(conn: sqlite3.Connection, ledger: Optional[AuditLedger] = None,
                    *, live: str = TABLE_LIVE, raw_new: str = TABLE_RAW_NEW,
                    legacy: str = TABLE_LEGACY) -> bool:
    """门禁 RED 场景反向改名：live→raw_new、legacy→live；回到旧 qfq 可读态（§4.3 a）。"""
    t_live, t_new, t_legacy = _safe_ident(live), _safe_ident(raw_new), _safe_ident(legacy)
    prior_fk = None
    try:
        row = conn.execute("PRAGMA foreign_keys").fetchone()
        prior_fk = row[0] if row else None
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ALTER TABLE %s RENAME TO %s" % (t_live, t_new))
        conn.execute("ALTER TABLE %s RENAME TO %s" % (t_legacy, t_live))
        conn.execute("COMMIT")
        if ledger is not None:
            ledger.append("ROLLBACK", reason="gate_red：反向改名回到旧 qfq 表",
                          chain=[{"from": t_live, "to": t_new},
                                 {"from": t_legacy, "to": t_live}])
        return True
    except Exception as exc:                                   # noqa: BLE001
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if ledger is not None:
            ledger.append("ROLLBACK", reason="rollback_switch 失败：%s" % str(exc)[:160])
        return False
    finally:
        if prior_fk is not None:
            try:
                conn.execute("PRAGMA foreign_keys=%s" % ("ON" if int(prior_fk) else "OFF"))
            except sqlite3.Error:
                pass


# ────────────────────────────────────────────────────────────
# 停调度三态（R4 §4.5，V4-8/9）
# ────────────────────────────────────────────────────────────
def _default_scheduler_cfg() -> Dict[str, Any]:
    """与 scheduler.DEFAULT_CFG 同口径（避免 import scheduler 触发其数据目录副作用）。"""
    return {"enabled": True, "sync_time": "15:40", "scan_time": "15:50",
            "factor_time": "16:10"}


def check_no_inflight() -> Dict[str, Any]:
    """三条判据实测：factor_run.json.running 空 / 运行锁可获取 / 无存活长任务子进程。"""
    out: Dict[str, Any] = {"running_empty": False, "lock_acquirable": False,
                           "no_live_child": True, "detail": {}}
    try:
        import factor_run as FR
        running = FR.read().get("running")
        out["running_empty"] = not bool(running)
        out["detail"]["running"] = running
        tok = FR.acquire_lock(ttl=5, run_id="prod_rebuild_probe")
        out["lock_acquirable"] = bool(tok.get("ok"))
        if tok.get("ok"):
            FR.release_lock(tok.get("token"))
        out["detail"]["lock_reason"] = tok.get("reason")
    except Exception as exc:                                   # noqa: BLE001
        out["detail"]["factor_run_error"] = str(exc)[:160]
    try:
        import psutil  # type: ignore
        names = {"run_factor_pipeline.py", "factor_score.py", "bulk_backfill.py"}
        live = []
        for proc in psutil.process_iter(["name", "cmdline"]):
            cmd = " ".join((proc.info.get("cmdline") or []))
            if any(n in cmd for n in names) and proc.pid != os.getpid():
                live.append(proc.pid)
        out["no_live_child"] = (len(live) == 0)
        out["detail"]["live_pids"] = live
    except ImportError:
        out["detail"]["psutil"] = "未安装，子进程判据跳过（不阻断）"
    return out


def pause_scheduler(cfg_path: str, ledger: Optional[AuditLedger] = None,
                    *, check_inflight: bool = True) -> Dict[str, Any]:
    """暂停调度器：三态处理（§4.5）。返回 backup（供 resume 用）。

    - 文件不存在：config_existed=false → 写 DEFAULT_CFG+enabled=false；恢复时删文件；
    - 存在且 enabled=true：备份字节+sha256 → 覆写 enabled=false；
    - 存在且 enabled=false：already_paused，不改字节。
    """
    abs_cfg = os.path.abspath(cfg_path)
    existed = os.path.exists(abs_cfg)
    raw = open(abs_cfg, "rb").read() if existed else b""
    enabled: Optional[bool] = None
    if existed:
        try:
            enabled = bool(json.loads(raw.decode("utf-8")).get("enabled"))
        except Exception:
            enabled = None
    backup: Dict[str, Any] = {
        "config_existed": existed,
        "config_path": abs_cfg,
        "sha256": _sha256_bytes(raw) if existed else None,
        "bytes_b64": base64.b64encode(raw).decode("ascii") if existed else None,
        "enabled_before": enabled,
        "already_paused": bool(existed and enabled is False),
    }
    if not existed:
        new_cfg = dict(_default_scheduler_cfg())
        new_cfg["enabled"] = False
        payload = json.dumps(new_cfg, ensure_ascii=False, indent=2).encode("utf-8")
    elif enabled is True:
        d = json.loads(raw.decode("utf-8"))
        d["enabled"] = False
        payload = json.dumps(d, ensure_ascii=False, indent=2).encode("utf-8")
    else:
        payload = raw  # already false：字节不变
    if not (existed and enabled is False):
        parent = os.path.dirname(abs_cfg)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(abs_cfg, "wb") as fh:
            fh.write(payload)
    if ledger is not None:
        ledger.append("PHASE", n="1a'", name="scheduler_paused",
                      config_path=abs_cfg, config_existed=existed,
                      config_sha256=backup["sha256"],
                      already_paused=backup["already_paused"],
                      inflight=check_no_inflight() if check_inflight else {"skipped": True})
    return backup


def resume_scheduler(backup: Dict[str, Any], ledger: Optional[AuditLedger] = None) -> bool:
    """恢复调度器：三态逆操作。不存在态删文件；存在态按备份字节原样写回+sha 校验。"""
    abs_cfg = os.path.abspath(backup.get("config_path") or "")
    if not backup.get("config_existed"):
        try:
            if os.path.exists(abs_cfg):
                os.remove(abs_cfg)
        except OSError:
            pass
        existed_after = os.path.exists(abs_cfg)
        if ledger is not None:
            ledger.append("PHASE", n="1d'", name="scheduler_resumed",
                          config_path=abs_cfg, config_existed=False,
                          removed=not existed_after)
        return not existed_after
    raw = base64.b64decode((backup.get("bytes_b64") or "").encode("ascii"))
    parent = os.path.dirname(abs_cfg)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(abs_cfg, "wb") as fh:
        fh.write(raw)
    ok = _sha256_bytes(open(abs_cfg, "rb").read()) == backup.get("sha256")
    if ledger is not None:
        ledger.append("PHASE", n="1d'", name="scheduler_resumed",
                      config_path=abs_cfg, config_existed=True, sha256_ok=ok)
    return ok


# ────────────────────────────────────────────────────────────
# 阶段 A 编排：建影表 + 全量抓取写满 + 断点续跑 + 校验
# ────────────────────────────────────────────────────────────
def run_phase_a(args: argparse.Namespace, ledger: AuditLedger,
                paths: Dict[str, str]) -> Dict[str, Any]:
    """阶段 A（耗时、可中断）。旧 stock_daily 全程一字不动。"""
    from rebuild_daily import fetch_pair, audit_multiplicative  # 仅纯函数
    import bs_guard

    guard = bs_guard.Guard(path=paths["quota"])
    ledger.append("PHASE", n=1, name="phase_a_start", quota_path=paths["quota"],
                  quota_remaining=guard.remaining())
    conn = sqlite3.connect(paths["db"], timeout=120)
    result: Dict[str, Any] = {"ok": False, "done": 0, "failed": 0, "skipped": []}
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        create_shadow_table(conn, table=TABLE_RAW_NEW, with_adj_factor=False)
        create_shadow_table(conn, table=TABLE_ADJ, with_adj_factor=True)
        conn.commit()
        ledger.append("PHASE", n=1, name="shadow_tables_created",
                      write_targets={"raw": TABLE_RAW_NEW, "adj": TABLE_ADJ})

        # universe：显式 --symbols 或旧表全量
        if args.symbols:
            universe = [s.strip() for s in args.symbols.split(",") if s.strip()]
        else:
            universe = [r[0] for r in conn.execute(
                "SELECT DISTINCT symbol FROM %s ORDER BY symbol" % _safe_ident(TABLE_LIVE))]
        # 抓取窗口统一走 resolve_fetch_window：CLI 不传 --start 时取旧表 MIN(date)，
        # 绝不再退化成 end_date；start>=end_date 由该函数 fail-closed 抛错。
        start, end_date = resolve_fetch_window(
            conn, start_arg=args.start, end_arg=args.end_date, live_table=TABLE_LIVE)
        ledger.append("PHASE", n=1, name="fetch_window",
                      start=start, end_date=end_date,
                      start_source="arg" if args.start else "old_table_min",
                      end_source="arg" if args.end_date else "old_table_max")
        tolerance = int(args.tolerance) if args.tolerance is not None else 15

        progress = load_progress(paths["progress"])
        if progress.get("lock_id") and progress.get("lock_id") != ledger.lock_id:
            ledger.append("RECONCILE", reason="progress.lock_id 与本次 START 不一致，本次为准",
                          progress_lock_id=progress.get("lock_id"))
        # §2.2：账本记 done 的票若影子表里没有 → RECONCILE，以库为准（不信任进度文件）。
        truth_done_now = {
            r[0] for r in conn.execute(
                "SELECT DISTINCT symbol FROM %s" % _safe_ident(TABLE_ADJ))}
        reconcile_progress(progress, ledger, truth_done_now)

        done = success = failed = 0
        skipped: List[str] = []
        done_symbols: List[str] = []
        for sym in universe:
            done += 1
            if symbol_is_complete(conn, sym, table_raw=TABLE_RAW_NEW,
                                  table_adj=TABLE_ADJ, end_date=end_date,
                                  tolerance=tolerance):
                skipped.append(sym)
                done_symbols.append(sym)
                save_progress(paths["progress"], lock_id=ledger.lock_id, phase="a",
                              total=len(universe), done=done, success=success,
                              failed=failed, skipped_symbols=skipped, active_symbol=sym,
                              done_symbols=done_symbols)
                continue
            try:
                guard.require_can_run(2)
                pair = fetch_pair(sym, _bs_code(sym), start, end_date or "", guard)
                audit = audit_multiplicative(pair)
                conn.execute("BEGIN IMMEDIATE")
                w = write_pair_to(conn, pair, table_raw=TABLE_RAW_NEW, table_adj=TABLE_ADJ)
                conn.commit()
                success += 1
                row_sha = _sha256_bytes(json.dumps(
                    pair["bars"], ensure_ascii=False, sort_keys=True).encode("utf-8"))[:16]
                ledger.append("SYMBOL_DONE", symbol=sym, n_bars=w["adj"],
                              sha=row_sha, steps=audit.get("nSteps", 0),
                              write_targets={"raw": TABLE_RAW_NEW, "adj": TABLE_ADJ})
                done_symbols.append(sym)
                save_progress(paths["progress"], lock_id=ledger.lock_id, phase="a",
                              total=len(universe), done=done, success=success,
                              failed=failed, skipped_symbols=skipped, active_symbol=sym,
                              done_symbols=done_symbols)
            except Exception as exc:                           # noqa: BLE001
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                msg = str(exc)
                if "黑名单" in msg or "blacklist" in msg.lower():
                    ledger.append("PAUSE", reason="baostock 黑名单，立即停止不重试",
                                  symbol=sym, detail=msg[:160])
                    failed += 1
                    break
                if "额度" in msg or "Quota" in msg:
                    ledger.append("PAUSE", reason="额度用尽，次日 RESUME",
                                  symbol=sym, detail=msg[:160])
                    failed += 1
                    break
                # 网络断/其它：单票重试 1 次
                retry_ok = False
                try:
                    guard.require_can_run(2)
                    pair = fetch_pair(sym, _bs_code(sym), start, end_date or "", guard)
                    conn.execute("BEGIN IMMEDIATE")
                    write_pair_to(conn, pair, table_raw=TABLE_RAW_NEW, table_adj=TABLE_ADJ)
                    conn.commit()
                    retry_ok = True
                    success += 1
                except Exception as exc2:                      # noqa: BLE001
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    ledger.append("SYMBOL_DONE", symbol=sym, n_bars=0,
                                  error=str(exc2)[:160], failed=True)
                    failed += 1
                if not retry_ok:
                    continue

        inputs = collect_verification_inputs(
            conn, old_table=TABLE_LIVE, raw_table=TABLE_RAW_NEW, adj_table=TABLE_ADJ,
            skipped={s: "断点续跑时已完成（真相源判定）" for s in skipped},
            tolerance=tolerance)
        verdict = verify_three_levels(**inputs)
        _atomic_write_json(paths["diff_report"], verdict["report"])
        ledger.append("PHASE", n=1, name="fetch_done", verdict_ok=verdict["ok"],
                      l1=verdict["l1"], l2_missing=len(verdict["l2"]["missing"]),
                      l3_gaps=len(verdict["l3"]["gap_symbols"]),
                      diff_report=paths["diff_report"])
        result.update({"ok": bool(verdict["ok"]), "done": done, "failed": failed,
                       "skipped": skipped, "verdict": verdict})
        return result
    finally:
        conn.close()


# ────────────────────────────────────────────────────────────
# CLI
# ────────────────────────────────────────────────────────────
def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="生产库全量重抓执行入口（§8.9 第①步，四把锁 + 审计账本）")
    ap.add_argument("--i-know-prod", action="store_true",
                    help="显式生产确认（不可缩写、不可默认 true）")
    ap.add_argument("--yes", action="store_true", help="非交互环境的二次确认")
    ap.add_argument("--operator", default="", help="人工确认的操作员名（与 git user 双记）")
    ap.add_argument("--phase", choices=("a", "b"), default=None, help="执行阶段")
    ap.add_argument("--rollback", action="store_true", help="阶段 B 后回滚到旧 qfq 表")
    ap.add_argument("--pause-scheduler", action="store_true", help="暂停调度器（三态）")
    ap.add_argument("--resume-scheduler", action="store_true", help="恢复调度器（三态逆操作）")
    ap.add_argument("--symbols", default="", help="逗号分隔；不传则旧表全量")
    ap.add_argument("--start", default="", help="抓取起始日")
    ap.add_argument("--end-date", default="", help="完成判定 end_date（默认旧表 MAX(date)）")
    ap.add_argument("--tolerance", type=int, default=None,
                    help="日期缺口容差（默认 SINCE_TOLERANCE_DAYS=15）")
    ap.add_argument("--quota-path", default="", help="独立额度文件（默认 db 目录/bs_quota_prod.json）")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    paths = _resolve_paths()

    # 四把锁：任何写盘之前（START 之前）判定，缺一即退出、进程状态零改变。
    ok, reason = check_four_locks(args, paths)
    if not ok:
        print("拒绝执行：%s" % reason, file=sys.stderr)
        return 2

    if args.quota_path:
        paths["quota"] = os.path.abspath(args.quota_path)

    lock_id = uuid.uuid4().hex
    git_user = _git_user()
    operator = args.operator.strip() or git_user
    ledger = AuditLedger(
        path=paths["audit"], lock_id=lock_id, db_abs=paths["db"],
        operator=operator, git_user=git_user, git_commit=_git_commit(),
        cmd=" ".join(sys.argv[1:]), quota_path=paths["quota"],
        symbols_planned=len([s for s in args.symbols.split(",") if s.strip()])
        if args.symbols else -1)
    ledger.start()   # 第一处写盘 = START

    if not (args.phase or args.rollback or args.pause_scheduler or args.resume_scheduler):
        print("已写 START 审计（lock_id=%s）；未指定 --phase/--rollback/调度操作，退出。"
              % lock_id)
        ledger.append("END", status="noop")
        return 0

    if args.pause_scheduler:
        backup = pause_scheduler(paths["scheduler_cfg"], ledger)
        print("调度器已暂停：%s（existed=%s already_paused=%s）"
              % (backup["config_path"], backup["config_existed"], backup["already_paused"]))
        # 演练时把 backup 落盘供 --resume-scheduler 读取（真实执行由编排层保管）
        _atomic_write_json(os.path.join(paths["db_dir"], "scheduler_pause_backup.json"), backup)
        ledger.append("END", status="paused")
        return 0

    if args.resume_scheduler:
        backup = _read_json(os.path.join(paths["db_dir"], "scheduler_pause_backup.json"), None)
        if not isinstance(backup, dict):
            print("未找到 scheduler_pause_backup.json，无法恢复", file=sys.stderr)
            ledger.append("END", status="resume_failed_no_backup")
            return 3
        ok = resume_scheduler(backup, ledger)
        print("调度器已恢复：%s（sha256_ok=%s）" % (backup.get("config_path"), ok))
        ledger.append("END", status="resumed" if ok else "resume_failed")
        return 0 if ok else 3

    conn = sqlite3.connect(paths["db"], timeout=120)
    try:
        if args.rollback:
            ok = rollback_switch(conn, ledger)
            print("回滚切换：%s" % ("成功（旧 qfq 表可读）" if ok else "失败（已 ROLLBACK）"))
            ledger.append("END", status="rolled_back" if ok else "rollback_failed")
            return 0 if ok else 3
        if args.phase == "a":
            result = run_phase_a(args, ledger, paths)
            print("阶段 A：ok=%s done=%s failed=%s skipped=%s"
                  % (result["ok"], result["done"], result["failed"], len(result["skipped"])))
            ledger.append("END", status="phase_a_done" if result["ok"] else "phase_a_fail")
            return 0 if result["ok"] else 3
        if args.phase == "b":
            ok = phase_b_switch(conn, ledger)
            print("阶段 B 单事务切换：%s" % ("成功" if ok else "失败（已 ROLLBACK，旧表可读）"))
            ledger.append("END", status="commit_switch" if ok else "switch_failed")
            return 0 if ok else 3
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
