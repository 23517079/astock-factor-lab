#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""outcome_ledger.py — 事后记账 + 样本门槛（T11 内核）

职责边界
--------
只做三件事：**冻结决策、幂等后验、派生统计**。
* `decision_ledger` 在 T 日一次性 INSERT，之后**没有任何 UPDATE 路径** —— 决策
  里不含任何 >T 的信息，这是防前视第一条不变量（I1）。
* `outcome_ledger` 在 T+1 / T+h 之后才填价格与结论，按
  `(signal_id, horizon_d, engine_version)` 幂等；**已结算**（hit/miss/neutral/
  unable）的结论永不重算（I3）。**pending 是唯一例外**：它随 T+1 / T+h 到位
  按阶段回填（先填冻结的 entry_date/entry_price，再算 exit 与 verdict），
  这是设计允许的语义，不构成前视 —— 回填只发生在买入/平仓日已经过去之后。
* 统计是只读派生视图，样本不足时比率字段返回 `None` 而不是 0 —— 拿 0 冒充
  「命中率 0%」会让用户把「没样本」误读成「一次都没命中」。

基准价口径（I2，最高风险点）
---------------------------
基准价 = `open[T+1]`，平仓价 = `close[T+h]`。本模块**不自己算标签**：
每个 horizon 都调 `factor_eval.load_forward_returns(close_wide, h, "s1_open",
open_wide)`，用它的 `fwd.loc[T, symbol]` 定位；再用同一组日期取 entry/exit
价格，并断言自算比与该函数的差 < 1e-12。任何一天/一价的错位都会在这里炸，
而不是悄悄产出一份看着很漂亮的命中率。

只用价格字段
------------
生产库里 688 票的 `volume/turnover` 被同源放大约 100 倍，`open/close` 干净。
本模块（含所有后验与统计）**禁用 volume/turnover 做任何判定**；
`display_close` 只是 T 日展示价，绝不当基准价。

失败边界
--------
写账本是非主链路：`step_ledger()` 独立连接、独立事务，普通异常吞成 warning；
唯独**前视断言失败**（AssertionError）标 `fatal=True`，由 pipeline 映射 exit 2，
不能当成「没数据、等下次」的 exit 4。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

import factor_eval as fe
import factor_run as FR

# ── 版本与口径常量（改变判定口径必须手工 bump，并在此注明原因）──
# v1.0.0：初版。deadband=0、净收益按冻结的 round_trip_bps 扣、horizon=1/3/5/10，
#         基准价 open[T+1]、平仓价 close[T+h]，只用 open/close。
ENGINE_VERSION = "v1.0.0"
LEDGER_SCHEMA_VERSION = "1"
HORIZONS: Tuple[int, ...] = (1, 3, 5, 10)
MIN_SAMPLES = 30
UNABLE_RATE_LIMIT = 0.50
DEFAULT_DEADBAND = 0.0
DIRTY_RET_ABS = 5.0                  # |gross_ret| > 500% 视为脏价格

# round_trip_bps 的冻结默认值：与 T08 当前 a_share ×1 的 31.2bp 一致。
# 账本一旦落库就不再随费率表变化 —— 改口径请 bump ENGINE_VERSION。
DEFAULT_ROUND_TRIP_BPS = 31.2

UNABLE_REASONS = ("missing_open", "missing_close", "insufficient_bars",
                  "suspended", "dirty_price")

DDL_DECISION = """
CREATE TABLE IF NOT EXISTS decision_ledger (
    signal_id       TEXT PRIMARY KEY,
    pick_date       TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    name            TEXT,
    rank            INTEGER,
    score           REAL,
    universe        INTEGER,
    percentile      REAL,
    valid_factors   INTEGER,
    factors         TEXT NOT NULL,
    weights         TEXT,
    signal_parts    TEXT,
    signal_label    TEXT,
    exit_rule       TEXT,
    display_close   REAL,
    entry_mode      TEXT NOT NULL,
    horizon_d       INTEGER NOT NULL,
    round_trip_bps  REAL NOT NULL,
    deadband        REAL NOT NULL,
    evidence_gate   TEXT,
    engine_version  TEXT NOT NULL,
    config_sig      TEXT NOT NULL,
    run_id          TEXT,
    created_at      TEXT NOT NULL
)
"""
DDL_DECISION_IDX_DATE = ("CREATE INDEX IF NOT EXISTS idx_decision_date "
                         "ON decision_ledger(pick_date)")
DDL_DECISION_IDX_SYMBOL = ("CREATE INDEX IF NOT EXISTS idx_decision_symbol "
                           "ON decision_ledger(symbol)")

DDL_OUTCOME = """
CREATE TABLE IF NOT EXISTS outcome_ledger (
    outcome_id      TEXT PRIMARY KEY,
    signal_id       TEXT NOT NULL,
    horizon_d       INTEGER NOT NULL,
    engine_version  TEXT NOT NULL,
    entry_date      TEXT,
    entry_price     REAL,
    exit_date       TEXT,
    exit_price      REAL,
    gross_ret       REAL,
    net_ret         REAL,
    verdict         TEXT NOT NULL,
    unable_reason   TEXT,
    data_quality    TEXT NOT NULL DEFAULT 'ok',
    computed_at     TEXT NOT NULL,
    FOREIGN KEY(signal_id) REFERENCES decision_ledger(signal_id),
    UNIQUE(signal_id, horizon_d, engine_version)
)
"""
DDL_OUTCOME_IDX_SIGNAL = ("CREATE INDEX IF NOT EXISTS idx_outcome_signal "
                          "ON outcome_ledger(signal_id)")
DDL_OUTCOME_IDX_VERDICT = ("CREATE INDEX IF NOT EXISTS idx_outcome_verdict "
                           "ON outcome_ledger(verdict)")


def _canon(obj: Any) -> str:
    """稳定序列化（key 排序、无多余空白），用于签名与冻结 JSON。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def config_signature(config: Mapping[str, Any], round_trip_bps: float) -> str:
    """只含影响结果的参数；runId / 时间戳等瞬态一律不进签名。"""
    subset = {
        "horizon": int(config.get("horizon", 5)),
        "entry": str(config.get("entry", "s1_open")),
        "top": int(config.get("top", 10)),
        "weight": str(config.get("weight", "equal")),
        "weightMode": str(config.get("weightMode", "t_half")),
        "rollStep": int(config.get("rollStep", 20)),
        "rollSelectWindow": int(config.get("rollSelectWindow", 120)),
        "costProfile": str(config.get("costProfile", "a_share")),
        "costMultiplier": float(config.get("costMultiplier", 1.0)),
        "round_trip_bps": float(round_trip_bps),
        "deadband": float(config.get(
            "deadband", config.get("outcomeDeadband", DEFAULT_DEADBAND))),
    }
    return hashlib.sha256(_canon(subset).encode("utf-8")).hexdigest()[:12]


def signal_id(pick_date: str, symbol: str, config_sig: str,
              engine_version: str = ENGINE_VERSION) -> str:
    """配置或版本一变即新信号，旧账本天然隔离。"""
    return "%s|%s|%s|%s" % (str(pick_date), str(symbol), str(config_sig),
                            str(engine_version))


def init_schema(conn: sqlite3.Connection) -> None:
    """幂等建表；调用方负责事务边界。"""
    for ddl in (DDL_DECISION, DDL_DECISION_IDX_DATE, DDL_DECISION_IDX_SYMBOL,
                DDL_OUTCOME, DDL_OUTCOME_IDX_SIGNAL, DDL_OUTCOME_IDX_VERDICT):
        conn.execute(ddl)


def record_decisions(
    conn: sqlite3.Connection,
    picks: Mapping[str, Any],
    weights: Mapping[str, float],
    factor_meta: Mapping[str, Any],
    evidence_gate: Mapping[str, Any],
    config: Mapping[str, Any],
    round_trip_bps: float,
    run_id: str,
    now_iso: str,
) -> Dict[str, Any]:
    """T 日落账：只 INSERT OR IGNORE decision_ledger，绝不 UPDATE。

    `factor_meta` 保留在签名里供调用方传入冻结上下文；DDL 的 `factors` /
    `weights` 已足够复原入选因子与其权重，不额外冗余存一份 meta。
    """
    pick_date = str(picks.get("date") or "")
    rows = list(picks.get("picks") or [])
    if not pick_date or not rows:
        return {"inserted": 0, "skipped": 0, "pick_date": pick_date}

    sig = config_signature(config, round_trip_bps)
    factors_json = _canon([str(k) for k in (weights or {}).keys()])
    weights_json = _canon({str(k): float(v) for k, v in (weights or {}).items()})
    gate_json = _canon(dict(evidence_gate or {}))
    entry_mode = str(config.get("entry", "s1_open"))
    horizon_main = int(config.get("horizon", 5))
    deadband = float(config.get(
        "deadband", config.get("outcomeDeadband", DEFAULT_DEADBAND)))

    inserted = 0
    for p in rows:
        sym = str(p.get("symbol") or "")
        if not sym:
            continue
        sid = signal_id(pick_date, sym, sig, ENGINE_VERSION)
        cur = conn.execute(
            """INSERT OR IGNORE INTO decision_ledger (
                signal_id, pick_date, symbol, name, rank, score, universe,
                percentile, valid_factors, factors, weights, signal_parts,
                signal_label, exit_rule, display_close, entry_mode, horizon_d,
                round_trip_bps, deadband, evidence_gate, engine_version,
                config_sig, run_id, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sid, pick_date, sym, p.get("name"), int(p.get("rank") or 0),
             float(p.get("score") or 0.0), int(p.get("universe") or 0),
             float(p.get("percentile") or 0.0),
             int(p.get("validFactors") or p.get("valid_factors") or 0),
             factors_json, weights_json,
             _canon(list(p.get("contributions") or [])),
             str(p.get("signal") or "买入观察"),
             str(p.get("exitRule") or p.get("exit_rule") or ""),
             p.get("close"),                       # 仅展示，绝不作基准价
             entry_mode, horizon_main, float(round_trip_bps), deadband,
             gate_json, ENGINE_VERSION, sig, str(run_id or ""), str(now_iso)))
        inserted += int(cur.rowcount > 0)
    return {"inserted": inserted, "skipped": len(rows) - inserted,
            "pick_date": pick_date}


def compute_verdict(
    entry_price: Optional[float],
    exit_price: Optional[float],
    round_trip_bps: float,
    deadband: float,
    reason: Optional[str] = None,
) -> Tuple[str, Optional[float], Optional[float], Optional[str]]:
    """纯函数：返回 `(verdict, gross_ret, net_ret, unable_reason)`。

    净收益口径按 DDL：`gross - round_trip_bps / 10000`（冻结bps，线性扣）。
    `> deadband` → hit，`< -deadband` → miss，精确等于死区 → neutral。
    """
    if reason:
        return ("unable", None, None, str(reason))
    try:
        e = float(entry_price) if entry_price is not None else float("nan")
        x = float(exit_price) if exit_price is not None else float("nan")
    except (TypeError, ValueError):
        return ("unable", None, None, "dirty_price")
    if not np.isfinite(e) or e <= 0:
        return ("unable", None, None, "missing_open")
    if not np.isfinite(x) or x <= 0:
        return ("unable", None, None, "missing_close")
    gross = float(x / e - 1.0)
    if not np.isfinite(gross) or abs(gross) > DIRTY_RET_ABS:
        return ("unable", None, None, "dirty_price")
    net = float(gross - float(round_trip_bps) / 10000.0)
    db = float(deadband)
    if net > db:
        return ("hit", gross, net, None)
    if net < -db:
        return ("miss", gross, net, None)
    return ("neutral", gross, net, None)


def _outcome_id(signal: str, h: int, engine_version: str) -> str:
    return "%s|%d|%s" % (signal, int(h), str(engine_version))


def settle(
    conn: sqlite3.Connection,
    close_wide: pd.DataFrame,
    open_wide: pd.DataFrame,
    as_of: str,
    now_iso: str,
    engine_version: str = ENGINE_VERSION,
    max_signals: int = 0,
) -> Dict[str, Any]:
    """扫描 decision_ledger，对每个 h∈HORIZONS 生成/回填 outcome。

    两阶段、每阶段只写一次：
      * T+1 已到、T+h 未到 → 只填 `entry_date`（冻结）与 `entry_price`，
        verdict 保持 pending；
      * T+h 已到 → 算 exit/gross/net/verdict 并回填。

    只有 verdict='pending' 的行允许 UPDATE（WHERE 必须带这个条件）；
    已结算的 hit/miss/neutral/unable 一律 continue 冻结，保住幂等与 I3。
    `entry_date` 一旦填入就不再变，连交易日历变动也不改历史结论。
    """
    decisions = conn.execute(
        "SELECT signal_id, pick_date, symbol, round_trip_bps, deadband "
        "FROM decision_ledger ORDER BY pick_date, signal_id").fetchall()
    if int(max_signals) > 0:
        decisions = decisions[:int(max_signals)]
    if not decisions:
        return {"created": 0, "pending": 0, "unable": 0, "settled": 0}

    dates = [str(d) for d in close_wide.index]
    pos = {d: i for i, d in enumerate(dates)}
    fwd_by_h: Dict[int, pd.DataFrame] = {
        h: fe.load_forward_returns(close_wide, int(h), "s1_open", open_wide)
        for h in HORIZONS}

    created = pending = unable = settled = matured = entry_filled = 0
    for sid, pick_date, sym, bps, deadband in decisions:
        s_date = str(pick_date)
        s_sym = str(sym)
        i = pos.get(s_date)
        if i is None:
            continue                                   # 日历里找不到推荐日 → 不生成
        for h in HORIZONS:
            oid = _outcome_id(str(sid), h, engine_version)
            row = conn.execute(
                "SELECT outcome_id, verdict, entry_price FROM outcome_ledger "
                "WHERE outcome_id=?", (oid,)).fetchone()
            # 已结算一律冻结；只有 pending 允许回填（P0）
            if row is not None and str(row[1]) != "pending":
                continue

            j1, jh = i + 1, i + int(h)
            d1 = dates[j1] if j1 < len(dates) else None
            dh = dates[jh] if jh < len(dates) else None
            # T+1 还没到（或超出 as_of）：连买入日都不存在，不生成任何行
            if d1 is None or str(as_of) < str(d1):
                continue

            # 阶段 A 与 B 共用同一份基准价（open[T+1]），与 load_forward_returns 同口径
            entry_price: Optional[float] = None
            if s_sym in open_wide.columns and d1 in open_wide.index:
                val = open_wide.at[d1, s_sym]
                entry_price = float(val) if val is not None and np.isfinite(val) else None
            entry_quality = "ok" if (entry_price is not None
                                     and entry_price > 0) else "suspect"

            if dh is None or str(as_of) < str(dh):
                # ── 阶段 A：买入日已到、平仓日未到，只填 entry，verdict 保持 pending ──
                if row is None:
                    conn.execute(
                        """INSERT OR IGNORE INTO outcome_ledger (
                            outcome_id, signal_id, horizon_d, engine_version,
                            entry_date, entry_price, exit_date, exit_price,
                            gross_ret, net_ret, verdict, unable_reason,
                            data_quality, computed_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (oid, str(sid), int(h), str(engine_version), d1,
                         entry_price, None, None, None, None, "pending",
                         "insufficient_bars", entry_quality, str(now_iso)))
                    created += 1
                elif row[2] is None:                   # 只在尚未填过时写一次
                    conn.execute(
                        """UPDATE outcome_ledger
                           SET entry_date=?, entry_price=?, data_quality=?
                           WHERE outcome_id=? AND verdict='pending'
                             AND entry_price IS NULL""",
                        (d1, entry_price, entry_quality, oid))
                    entry_filled += 1
                pending += 1
                continue

            # ── 阶段 B：T+h 已到，算完整结论并回填 ──
            exit_price: Optional[float] = None
            if s_sym in close_wide.columns and dh in close_wide.index:
                val = close_wide.at[dh, s_sym]
                exit_price = float(val) if val is not None and np.isfinite(val) else None
            reason: Optional[str] = None
            window = close_wide.loc[d1:dh, s_sym] if (
                s_sym in close_wide.columns) else pd.Series(dtype="float64")
            if int(window.notna().sum()) == 0:
                reason = "suspended"
            elif entry_price is None or entry_price <= 0:
                reason = "missing_open"
            elif exit_price is None or exit_price <= 0:
                reason = "missing_close"

            gross = net = None
            verdict = "unable" if reason else "pending"
            if reason is None:
                # I2：与 load_forward_returns 逐位核对，错位立刻炸（exit 2）
                fwd_val = fwd_by_h[int(h)].at[s_date, s_sym] if (
                    s_date in fwd_by_h[int(h)].index
                    and s_sym in fwd_by_h[int(h)].columns) else np.nan
                recalc = float(exit_price / entry_price - 1.0)
                assert np.isfinite(float(fwd_val)), (
                    "基准口径不自洽：%s/%s h=%d 的 fwd 为 NaN 但开平仓价均有效"
                    % (s_date, s_sym, h))
                assert abs(recalc - float(fwd_val)) < 1e-12, (
                    "基准口径错位：%s/%s h=%d 自算 %.12f != "
                    "load_forward_returns %.12f（应取 open[T+1]、close[T+h]）"
                    % (s_date, s_sym, h, recalc, float(fwd_val)))
                verdict, gross, net, reason = compute_verdict(
                    entry_price, exit_price, float(bps), float(deadband))

            dq = "ok" if reason in (None, "insufficient_bars") else "suspect"
            if row is None:
                conn.execute(
                    """INSERT OR IGNORE INTO outcome_ledger (
                        outcome_id, signal_id, horizon_d, engine_version,
                        entry_date, entry_price, exit_date, exit_price,
                        gross_ret, net_ret, verdict, unable_reason,
                        data_quality, computed_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (oid, str(sid), int(h), str(engine_version), d1,
                     entry_price, dh, exit_price, gross, net, verdict, reason,
                     dq, str(now_iso)))
                created += 1
            else:
                # WHERE 带 verdict='pending'：已结算行即使再次扫描也不会被改写
                conn.execute(
                    """UPDATE outcome_ledger
                       SET entry_date=?, entry_price=?, exit_date=?, exit_price=?,
                           gross_ret=?, net_ret=?, verdict=?, unable_reason=?,
                           data_quality=?, computed_at=?
                       WHERE outcome_id=? AND verdict='pending'""",
                    (d1, entry_price, dh, exit_price, gross, net, verdict, reason,
                     dq, str(now_iso), oid))
                matured += 1
            if verdict == "unable":
                unable += 1
            else:
                settled += 1
    return {"created": created, "pending": pending, "unable": unable,
            "settled": settled, "matured": matured, "entryFilled": entry_filled}


def _group_stats(rows: Sequence[Mapping[str, Any]], min_samples: int,
                 unable_limit: float, note_prefix: str = "") -> Dict[str, Any]:
    """比率字段一律 `float|null`；样本不足用 None，绝不用 0 冒充。"""
    n_hit = sum(1 for r in rows if r["verdict"] == "hit")
    n_miss = sum(1 for r in rows if r["verdict"] == "miss")
    n_neutral = sum(1 for r in rows if r["verdict"] == "neutral")
    n_unable = sum(1 for r in rows if r["verdict"] == "unable")
    n = n_hit + n_miss + n_neutral
    nets = [float(r["net_ret"]) for r in rows
            if r["verdict"] in ("hit", "miss", "neutral")
            and r["net_ret"] is not None and np.isfinite(float(r["net_ret"]))]
    enough = n >= int(min_samples)
    unable_rate = (float(n_unable) / float(n + n_unable)) if (n + n_unable) else 0.0

    if not enough:
        status = "insufficient"
        note = "样本不足，仅供观察（已结算 %d 笔，门槛 %d）" % (n, int(min_samples))
    elif unable_rate > float(unable_limit):
        status = "observe"
        note = "unable 率偏高（%.0f%%），仅供观察，不构成买卖建议" % (unable_rate * 100)
    else:
        status = "ok"
        note = "历史 %d 笔结算样本，仅供观察，不构成买卖建议" % n
    return {
        "n": int(n), "nHit": int(n_hit), "nMiss": int(n_miss),
        "nNeutral": int(n_neutral), "nUnable": int(n_unable),
        "hitRate": float(n_hit / n) if enough and n else None,
        "netMean": float(sum(nets) / len(nets)) if enough and nets else None,
        "unableRate": float(unable_rate) if enough and (n + n_unable) else None,
        "status": status,
        "note": (note_prefix + note) if note_prefix else note,
    }


def outcome_stats(
    conn: sqlite3.Connection,
    engine_version: str = ENGINE_VERSION,
    min_samples: int = MIN_SAMPLES,
    unable_limit: float = UNABLE_RATE_LIMIT,
) -> Dict[str, Any]:
    """只读派生统计；status 只有 insufficient/observe/ok，**没有 pass**。"""
    rows = [dict(r) for r in conn.execute(
        "SELECT horizon_d, verdict, net_ret FROM outcome_ledger "
        "WHERE engine_version=?", (str(engine_version),)).fetchall()]
    overall = _group_stats(rows, min_samples, unable_limit)
    by_h: Dict[str, Any] = {}
    for h in HORIZONS:
        by_h[str(h)] = _group_stats(
            [r for r in rows if int(r["horizon_d"]) == int(h)],
            min_samples, unable_limit, note_prefix="%dd " % h)
    return {
        "asOf": "",                       # 由 contract_sync 注入 dataThrough
        "engineVersion": str(engine_version),
        "ledgerSchemaVersion": LEDGER_SCHEMA_VERSION,
        "minSamples": int(min_samples),
        "unableRateLimit": float(unable_limit),
        "deadband": float(DEFAULT_DEADBAND),
        "overall": overall,
        "byHorizon": by_h,
        "criterion": ("n<%d→比率全null且insufficient; unableRate>%.2f→observe; "
                      "否则ok（命中率仅供观察，不构成买卖建议）"
                      % (int(min_samples), float(unable_limit))),
    }


def step_ledger(
    conn_source_dsn: str,
    score_result: Mapping[str, Any],
    factor_score_json: Mapping[str, Any],
    config: Mapping[str, Any],
    as_of: str,
    run_id: str,
    verbose: bool = True,
) -> Dict[str, Any]:
    """独立连接 + 独立事务落账与结算；任何普通异常吞成 warning。

    AssertionError 单独标 `fatal=True`：那是前视/基准口径断言被撞穿，
    必须走 exit 2，不能当「写账失败」静默放过。
    """
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(conn_source_dsn), timeout=120)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN")
        init_schema(conn)

        bps = float(config.get("roundTripBps", DEFAULT_ROUND_TRIP_BPS))
        now_iso = FR.iso_now()
        decision = {"inserted": 0, "skipped": 0, "pick_date": None}
        if not bool(config.get("settleOnly", False)):
            decision = record_decisions(
                conn, factor_score_json.get("picks") or {},
                factor_score_json.get("weights") or {},
                factor_score_json.get("factorMeta") or {},
                factor_score_json.get("evidenceGate") or {},
                config, bps, run_id, now_iso)

        set_res: Dict[str, Any] = {"created": 0, "pending": 0,
                                   "unable": 0, "settled": 0}
        if not bool(config.get("ledgerOff", False)):
            close_wide = fe.load_price_wide(conn, "close")
            open_wide = fe.load_price_wide(conn, "open")
            set_res = settle(conn, close_wide, open_wide, str(as_of), now_iso)
        conn.commit()
        out = {"ok": True, "warning": None, "decision": decision,
               "settle": set_res, "engineVersion": ENGINE_VERSION}
        if verbose:
            print("[ledger] 决策 %d 行 / outcome 新建 %d（结算 %d、pending %d、"
                  "unable %d）" % (decision["inserted"], set_res["created"],
                                   set_res["settled"], set_res["pending"],
                                   set_res["unable"]), flush=True)
        return out
    except AssertionError as exc:                      # 前视断言：必须 exit 2
        if conn is not None:
            try:
                conn.rollback()
            except Exception:                          # noqa: BLE001
                pass
        return {"ok": False, "fatal": True,
                "warning": "ledger: 前视/基准断言失败：%s" % (str(exc)[:160])}
    except Exception as exc:                           # noqa: BLE001 — 非阻断
        if conn is not None:
            try:
                conn.rollback()
            except Exception:                          # noqa: BLE001
                pass
        return {"ok": False, "fatal": False,
                "warning": "ledger: %s: %s" % (type(exc).__name__, str(exc)[:160])}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:                          # noqa: BLE001
                pass


__all__ = [
    "ENGINE_VERSION", "LEDGER_SCHEMA_VERSION", "HORIZONS", "MIN_SAMPLES",
    "UNABLE_RATE_LIMIT", "DEFAULT_DEADBAND", "DIRTY_RET_ABS",
    "DEFAULT_ROUND_TRIP_BPS", "UNABLE_REASONS",
    "config_signature", "signal_id", "init_schema", "record_decisions",
    "settle", "compute_verdict", "outcome_stats", "step_ledger",
]
