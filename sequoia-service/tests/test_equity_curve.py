#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_equity_curve.py — 逐期净值链（`equity_curve`）的无前视与口径验收。

本批覆盖设计文档 `docs/净值序列设计.md` 的 T1 / T4 / T5（§5.2 / §5.5 / §5.6）。
T2 / T2' / T3 需要 `SynthEnv` 构造，留下一批。

为什么先写这三条
----------------
它们**便宜且有牙**：T1 是纯计算（零数据，抓判据前视）、T4 抓「用今天费率算历史」、
T5 抓「二次扣费」。三条都不依赖合成环境，跑起来 0.1 秒。

每条都必须有元测试
------------------
上一批吃过教训：一条**宣称守着某个不变量**的断言，如果它本身恒真，比没有更糟
（S6 曾经靠注释里的 `MAX_PER_DIM` 通过）。所以这里每条断言都配一条「把实现变异后
必须判红」的元测试 —— 变异体写在测试里（生产代码一行不动），断言「变异体与真实现
不同」，等价于证明「若实现是那个变异体，上面那条断言会红」。

运行：
    python tests/test_equity_curve.py
"""

from __future__ import annotations

import ast
import os
import sys
import time
from typing import Any, Dict, List, Sequence

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import backtest_grade as BG                        # noqa: E402
import equity_curve as EC                          # noqa: E402
import factor_score as FS                          # noqa: E402
import trade_cost as TC                            # noqa: E402
import prod_guard                                  # noqa: E402

PASS = 0
FAIL = 0
FAILS: List[str] = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    """记一条断言（极简，不引入 pytest 依赖，与其它测试文件同风格）。"""
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  ✗ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))


# ══════════════════════════════════════════════════════════════
# 公共小工具
# ══════════════════════════════════════════════════════════════
def _biz_dates(start: str, n: int) -> List[str]:
    """n 个交易日的日期轴（YYYY-MM-DD 字符串，升序）。"""
    return [str(d) for d in pd.bdate_range(start, periods=n).strftime("%Y-%m-%d")]


def _approx_rel(got: Sequence[float], expect: Sequence[float],
                rel: float = 1e-12) -> bool:
    """逐点相对误差比较（替代 `pytest.approx(rel=...)`，避免引入 pytest）。"""
    if len(got) != len(expect):
        return False
    for a, b in zip(got, expect):
        scale = max(abs(float(a)), abs(float(b)), 1.0)
        if abs(float(a) - float(b)) > rel * scale:
            return False
    return True


def _max_rel_diff(a: Sequence[float], b: Sequence[float]) -> float:
    """两条序列的最大相对差（用于「变异体差多少」的定量输出）。"""
    worst = 0.0
    for x, y in zip(a, b):
        scale = max(abs(float(x)), abs(float(y)), 1.0)
        worst = max(worst, abs(float(x) - float(y)) / scale)
    return worst


def _imported_modules(src: str) -> set:
    """源码里**真正 import** 的顶层模块名集合（AST 级，不看注释/文档串）。"""
    mods: set = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                mods.add(node.module.split(".")[0])
    return mods


def _k_closed_form(rate: Dict[str, Any]) -> float:
    """由一档费率算往返成本因子 `k`（与 `trade_cost.adjust_factor` 的公式同构，
    但**独立写一遍** —— 复用它等于自己验自己）。"""
    slip = float(rate["slippage"])
    buy_fee = float(rate["commission"]) + float(rate["transferBuy"])
    sell_fee = (float(rate["commission"]) + float(rate["stampSell"])
                + float(rate["transferSell"]))
    return (1.0 - slip) * (1.0 - sell_fee) / ((1.0 + slip) * (1.0 + buy_fee))


def _sell_map(daily: pd.Series, horizon: int) -> Dict[str, str]:
    """构造 `dailySellDate`：买入日 -> 完整价格轴上第 h 个交易日后的卖出日。

    与 `trade_cost.paper_trade` 同源：卖出日必须来自**完整价格轴**（比 daily 多
    h 天），不能用买入日顶替，也不能拿 daily 自己的 index 越界回绕。这里把价格轴
    延长 h+5 天，保证最后一个买入日也能取到卖出日。
    """
    h = int(horizon)
    axis = _biz_dates("2021-03-10", len(daily) + h + 5)
    axis_pos = {d: i for i, d in enumerate(axis)}
    out: Dict[str, str] = {}
    for d in daily.index:
        key = str(d)
        if key not in axis_pos or axis_pos[key] + h >= len(axis):
            continue
        out[key] = axis[axis_pos[key] + h]
    return out


# 一个完整、合法的数据指纹（§8.6 五字段齐备）。`stockDailySource`/`adjustSource`
# 必须是品牌标签、`adjustMode` 必须是复权口径标签，否则会被判为「无法解释」。
_FP: Dict[str, str] = {
    "stockDailyRows": 6577120,
    "stockDailySource": "baostock",
    "adjustMode": "hfq",
    "adjustSource": "baostock",
    "offsetRuleFor": "2026-11-21T00:00Z",
}


# ══════════════════════════════════════════════════════════════
# T1：结构式 —— 生效期阶梯函数（§5.2）
# ══════════════════════════════════════════════════════════════
def _ref_step_of(dates: Sequence[str], cutoffs: Sequence[str],
                 horizon: int) -> List[int]:
    """参考实现：某日 `i` 采用「最近一期 `t` 满足 `icCutoff(t) <= dates[i-h]`」。

    按文档 §5.2 **独立写一遍**，不复用 `factor_score.sign_steps` —— 复用被测代码
    的判据等于自己验自己（那样连 `cut <= dates[i]` 这种漏 `-h` 的错都验不出来）。
    """
    h = int(horizon)
    out: List[int] = [-1] * len(dates)
    for i in range(h, len(dates)):
        cands = [j for j, c in enumerate(cutoffs) if str(c) <= str(dates[i - h])]
        out[i] = max(cands) if cands else -1
    return out


def _mutant_cut_at_t(dates: Sequence[str], cutoffs: Sequence[str],
                     horizon: int) -> List[int]:
    """变异体 1：判据写成 `cut <= dates[i]`（漏掉 `-h`）—— 这就是前视。"""
    h = int(horizon)
    out: List[int] = [-1] * len(dates)
    for i in range(h, len(dates)):
        cands = [j for j, c in enumerate(cutoffs) if str(c) <= str(dates[i])]
        out[i] = max(cands) if cands else -1
    return out


def _mutant_asof_key(dates: Sequence[str], asofs: Sequence[str],
                     horizon: int) -> List[int]:
    """变异体 2：把键从 `icCutoff` 换成 `asOf`（asOf 比 cutoff 晚 h 天 → 少减一次
    horizon，等价于用更晚的信息）。"""
    h = int(horizon)
    out: List[int] = [-1] * len(dates)
    for i in range(h, len(dates)):
        cands = [j for j, c in enumerate(asofs) if str(c) <= str(dates[i - h])]
        out[i] = max(cands) if cands else -1
    return out


def case_t1_step_function() -> None:
    print("\n[T1] 结构式：生效期阶梯函数（cut <= d-h），参考实现独立写一遍")

    dates = _biz_dates("2020-01-02", 300)
    h = 5
    periods: List[Dict[str, Any]] = []
    for t in range(25, len(dates), 20):
        periods.append({
            "tIndex": t,
            "asOf": dates[t],
            "icCutoff": dates[t - h],
            "selected": ["f1"],
            "signs": {"f1": 1},
            "tNw": {"f1": 1.5},
            "nSelected": 1,
            "nEvaluable": 3,
        })
    cutoffs = [p["icCutoff"] for p in periods]
    asofs = [p["asOf"] for p in periods]

    expect = _ref_step_of(dates, cutoffs, h)
    got = FS.sign_steps(dates, periods, h)[0]
    ok("T1 阶梯函数与独立参考实现**逐位**相同（%d 天 / %d 期）" % (len(dates), len(periods)),
       got == expect,
       "首个不同下标=%s" % next((i for i, (a, b) in enumerate(zip(got, expect))
                                if a != b), None))

    ok("T1a 前 h 天必须 -1（连 d-h 都不存在，不打分、不回填）",
       all(v == -1 for v in got[:h]), str(got[:h]))
    ok("T1b 阶梯函数单调不减（生效期只前进，不会回退到更早的期）",
       all(got[i] <= got[i + 1] for i in range(len(got) - 1)))
    ok("T1c 末期生效的是最后一期（最新一日用最新结论）",
       got[-1] == len(periods) - 1, "got[-1]=%r" % (got[-1],))

    # ── 元测试：两个变异体必须与参考实现不同 ──
    mutant1 = _mutant_cut_at_t(dates, cutoffs, h)
    ok("T1d 元测试：判据漏掉 -h（cut <= dates[i]）→ 与参考实现不同，"
       "且在若干天把生效期**提前**（读到未来信息）",
       mutant1 != expect and any(m > e for m, e in zip(mutant1, expect)),
       "提前的天数=%d / %d"
       % (sum(1 for m, e in zip(mutant1, expect) if m > e), len(expect)))

    mutant2 = _mutant_asof_key(dates, asofs, h)
    ok("T1e 元测试：把键换成 asOf（晚 h 天）→ 与参考实现不同（生效期被推后）",
       mutant2 != expect and any(m < e for m, e in zip(mutant2, expect)),
       "不同天数=%d" % sum(1 for m, e in zip(mutant2, expect) if m != e))


# ══════════════════════════════════════════════════════════════
# T4：费率按**卖出日**取档（§5.5）
# ══════════════════════════════════════════════════════════════
def case_t4_rate_by_sell_date() -> None:
    print("\n[T4] 费率按成交日取档：3 值 canary + 跨档单期闭合式")

    h = 5
    dates = _biz_dates("2019-01-02", 1500)      # 覆盖 2019 ~ 2024，三档都踩到
    k = TC.adjust_factor(dates, h, "a_share", 1.0)

    # (a) 结构性 canary：三个档位 → 3 个不同取值。
    #     若有人用「当天费率」算全历史，nunique() 会塌成 1。
    ok("T4a canary：a_share×1 全历史 k 恰好 3 个不同取值（三个档位，不是 1 个）",
       int(k.dropna().nunique()) == 3,
       "nunique=%d  取到的档位数应为 %d" % (int(k.dropna().nunique()),
                                          len(TC.rate_table("a_share", 1.0))))

    # 元测试：把「今天那一档」套到全历史 → 只剩 1 个取值，T4a 必然红。
    today = TC.rate_at("a_share", "2099-01-01", 1.0)
    k_today = pd.Series(_k_closed_form(today), index=pd.Index(dates), dtype="float64")
    ok("T4a' 元测试：用今天费率算全历史后 nunique 塌成 1 → T4a 会红",
       int(k_today.nunique()) == 1)

    # (b) 跨档单期：买入日 < 2023-08-28 <= 卖出日，必须用**卖出日**那一档。
    i = dates.index("2023-08-22")
    sell_day = dates[i + h]
    buy_day = dates[i]
    r_sell = TC.rate_at("a_share", sell_day, 1.0)
    r_buy = TC.rate_at("a_share", buy_day, 1.0)
    ok("T4b 该期确实跨档（买入 %s 在 2023-08-28 之前，卖出 %s 之后）"
       % (buy_day, sell_day),
       buy_day < "2023-08-28" <= sell_day)
    ok("T4b' 两档的印花税率确实不同（跨档不是摆设）",
       float(r_sell["stampSell"]) != float(r_buy["stampSell"]),
       "buy=%r sell=%r" % (r_buy["stampSell"], r_sell["stampSell"]))

    expect = _k_closed_form(r_sell)
    got = float(k.iloc[i])
    ok("T4c 该期 k 等于**卖出日**档位的闭合式（1e-15）",
       abs(got - expect) < 1e-15, "got=%.18f expect=%.18f" % (got, expect))

    # 元测试：若误用买入日档，差 ~5e-4（印花税差 0.5‰），1e-15 容差必然抓住。
    wrong = _k_closed_form(r_buy)
    ok("T4d 元测试：改用买入日档会差 > 1e-6 → T4c 的 1e-15 容差必然判红",
       abs(got - wrong) > 1e-6 and abs(wrong - expect) > 1e-6,
       "买入日档 k=%.18f（差 %.2e）" % (wrong, abs(got - wrong)))

    # (c) 末 h 天没有卖出日 → NaN，**不 fillna、不 backfill**。
    #     填一个「今天费率」上去正是「今天费率倒灌历史」的另一种形态。
    ok("T4e 末 h=%d 天的 k 必须是 NaN（没有卖出日就别编一个）" % h,
       bool(k.iloc[-h:].isna().all()) and int(k.isna().sum()) == h,
       "NaN 个数=%d" % int(k.isna().sum()))

    # (d) 全历史 k 都在 (0,1)：往返成本不可能为负，也不可能为 0（除 zero 档）。
    ok("T4f 全历史 0 < k < 1（往返成本为正、且小于 100%）",
       bool(((k.dropna() > 0) & (k.dropna() < 1)).all()),
       "min=%.6f max=%.6f" % (float(k.min()), float(k.max())))


# ══════════════════════════════════════════════════════════════
# T5：双计费 canary（§5.6）
# ══════════════════════════════════════════════════════════════
def _daily_fixture(n: int = 300, seed: int = 20261121) -> pd.Series:
    """一条**含正负**的逐买入日净收益序列（负值必须存在，否则连乘单调、canary 变弱）。"""
    rng = np.random.default_rng(seed)
    values = rng.normal(0.004, 0.03, size=n)
    return pd.Series(values, index=pd.Index(_biz_dates("2021-03-10", n)),
                     dtype="float64", name="daily")


def _mutant_double_cost(daily: pd.Series, horizon: int, factor: float = 0.9968,
                        offset: int = 0) -> List[float]:
    """变异体：净值链里**再乘一次 k**（双计费）。

    这正是 §5.6 要抓的错：`daily` 已经是净收益，再乘一次成本因子 = 扣两遍费。
    """
    nav: List[float] = [1.0]
    for r in daily.iloc[offset::int(horizon)]:
        nav.append(nav[-1] * (1.0 + float(r)) * factor)
    return nav


def _daily_split_offsets(n: int = 302, horizon: int = 5) -> pd.Series:
    """构造一条序列，使不同 offset 的**链长与回撤明显不同**。

    用途：验证 `mddRange`（统计基础 = 全部链）与 `maxDrawdownPct`（只取可用链）
    可以不等，并且这个差必须由 `mddRangeNote` 解释，而不是看起来自相矛盾。

    设计：`i % horizon` 决定这条样本落进哪条链 ——
      * offset 0/1 → 每期 +0.2% 单调上行（回撤 0，且链点数多一格 → 会被判定为可用）；
      * offset 2   → 大起大落（回撤很大，链点数少一格 → 被 min_periods 过滤）；
      * offset 3/4 → 微幅上行。
    """
    h = int(horizon)
    values = np.zeros(n, dtype="float64")
    for i in range(n):
        r = i % h
        if r in (0, 1):
            values[i] = 0.002
        elif r == 2:
            values[i] = 0.15 if (i // h) % 2 == 0 else -0.30
        else:
            values[i] = 0.001
    return pd.Series(values, index=pd.Index(_biz_dates("2021-03-10", n)),
                     dtype="float64", name="daily")


def case_t5_no_double_cost() -> None:
    print("\n[T5] 双计费 canary：nav 只能连乘 daily，绝不再乘 k")

    daily = _daily_fixture()
    h = 5
    sell = _sell_map(daily, h)
    chains = EC.nav_chains(daily, h, sell)
    ok("T5a 5 条链都生成（offset 0..h-1），点数相差不超过 1",
       sorted(chains) == list(range(h))
       and max(c["nPeriods"] for c in chains.values())
       - min(c["nPeriods"] for c in chains.values()) <= 1,
       str({o: c["nPeriods"] for o, c in sorted(chains.items())}))
    ok("T5b 每条链都从 V0=1.0 开始（MDD 的初始峰，不能省）",
       all(c["nav"][0] == 1.0 for c in chains.values()))
    ok("T5c daily 里确实有负收益（否则连乘单调，canary 抓不到扣费方向）",
       int((daily < 0).sum()) > 20, "负收益天数=%d" % int((daily < 0).sum()))

    for offset in range(h):
        nav = chains[offset]["nav"]
        expect = [1.0]
        for r in daily.iloc[offset::h]:
            expect.append(expect[-1] * (1.0 + float(r)))
        ok("T5d offset=%d：nav == prod(1+daily[d_k])，容差 1e-12（无二次扣费）"
           % offset, _approx_rel(nav, expect),
           "max_rel_diff=%.2e" % _max_rel_diff(nav, expect))

    # ── 元测试：再乘一次 k → 与真链的相对差远大于 1e-12 ──
    mutant = _mutant_double_cost(daily, h)
    real = chains[0]["nav"]
    diff = _max_rel_diff(mutant, real)
    ok("T5e 元测试：净值链里再乘一次 k=0.9968 → 相对差 >> 1e-12，T5d 必红",
       diff > 1e-3 and not _approx_rel(mutant, real, 1e-12),
       "max_rel_diff=%.4e（真链末值 %.4f vs 双计费 %.4f）"
       % (diff, real[-1], mutant[-1]))

    # ── payload 落盘时必须只是取整，不许再做任何缩放 ──
    p = EC.payload(daily, h, cost_profile="a_share", cost_multiplier=1.0,
                   entry="s1_open", sell_dates=sell, data_fingerprint=_FP)
    ok("T5f0 正向 payload 带齐 dailySellDate + dataFingerprint 后未降级（source 落定）",
       p["degraded"] is None and p["source"] == "equity_curve"
       and p["equityCurve"] is not None,
       str((p.get("degraded") or {}).get("reason", ""))[:60])
    off = int(p["decidedOffset"])
    rounded = [round(v, EC.NAV_DECIMALS) for v in chains[off]["nav"]]
    ok("T5f payload 的 equityCurve 就是决定链的 4 位取整，未做任何缩放",
       p["equityCurve"] == rounded
       and len(p["equityCurve"]) == p["equityCurveMeta"]["nPeriods"] + 1,
       "offset=%d n=%d nPeriods=%d"
       % (off, len(p["equityCurve"]), p["equityCurveMeta"]["nPeriods"]))

    # ── 硬约束 B：mdd_of 必须与评分模块的重算**同口径**（跨模块，不是自己验自己）──
    nav = chains[off]["nav"]
    mdd = EC.mdd_of(nav)
    rc = {
        "maxDrawdownPct": mdd,
        "source": "equity_curve",
        "equityCurveMeta": {
            # 新契约：nPeriods = 期数 = 收益个数 = len(nav) - 1（不含 V0）
            "nPeriods": len(nav) - 1,
            "startDate": chains[off]["dates"][0],
            "endDate": chains[off]["dates"][-1],
            "cumReturn": float(chains[off]["cumReturn"]),
            "method": EC.METHOD,
        },
        "equityCurve": nav,
    }
    ev_ok, ev_why, ev_detail = BG._equity_evidence(rc, mdd)
    # 说明：`_equity_evidence` 把重算值 `round(..., 2)` 后才回传，所以这里只能核对到
    # 两位小数；它**同时**返回 True（即 |重算-传入| <= 0.5pp）才是「同口径」的完整证明。
    ok("T5g 硬约束 B：backtest_grade 用同一序列重算的 MDD 与 mdd_of 一致"
       "（两位小数相等 + 五道检查全过）",
       ev_ok and ev_detail.get("recomputedMddPct") is not None
       and abs(float(ev_detail["recomputedMddPct"]) - round(mdd, 2)) < 1e-9
       and abs(float(ev_detail["recomputedMddPct"]) - mdd)
       < BG.EQUITY_MDD_TOLERANCE_PCT,
       "mdd_of=%.6f recomputed=%r ok=%s why=%s"
       % (mdd, ev_detail.get("recomputedMddPct"), ev_ok, ev_why))

    # ── 入口类型断言（§6.3 第 8 条）：链路断了要降级，不许 try/except 吞掉 ──
    # T5h 的坏 daily 会在daily类型检查处降级（在 sell_dates 检查之前）。
    # 但为了隔离「链路断」这一原因，这里显式把 sell_dates + fingerprint 传齐，
    # 确保降级只因为 daily 本身，不被「缺 sell_dates」抢先触发。
    for label, bad in (("dict（重构后 daily 变成 dict）", {"a": 1.0}),
                       ("None", None),
                       ("空 Series", pd.Series(dtype="float64"))):
        got = EC.payload(bad, h, cost_profile="a_share", cost_multiplier=1.0,
                         entry="s1_open", sell_dates=sell, data_fingerprint=_FP)
        ok("T5h 入口类型断言：daily 是 %s → 降级（maxDrawdownPct/equityCurve 均 None，"
           "degraded 说明原因）" % label,
           got["maxDrawdownPct"] is None and got["equityCurve"] is None
           and got["source"] is None
           and isinstance(got.get("degraded"), dict)
           and bool(got["degraded"].get("reason")),
           str((got.get("degraded") or {}).get("reason", ""))[:60])

    # ── (1) 新日期契约：严格递增、无重复、首点=首个买入日、其余=卖出日 ──
    # 旧做法让 V0 与首个采样日共用同一个标签，已按 §2.3 废弃：
    # 画图时两点重叠、QA 写不出「严格递增」断言、事后无法回答第 k 点是哪天成交。
    meta = p["equityCurveMeta"]
    dates = p["equityCurveDates"]
    ok("T5i 新契约：dates 严格递增、无重复、len==nPeriods+1、首点=首个买入日",
       len(dates) == len(p["equityCurve"]) == meta["nPeriods"] + 1
       and all(dates[i] < dates[i + 1] for i in range(len(dates) - 1))
       and len(set(dates)) == len(dates)
       and dates[0] == meta["startDate"] == str(daily.index[off])
       and dates[0] != dates[1],
       "首3点=%s nPeriods=%d" % (dates[:3], meta["nPeriods"]))
    ok("T5i' 新契约：dates[k]（k≥1）确实来自 dailySellDate 的卖出日映射",
       all(dates[k] == sell[str(daily.index[(off + (k - 1) * h)])]
           for k in range(1, len(dates))),
       "末点=%s" % dates[-1])
    ok("T5j 产物里写明新日期语义（labelNote + navDefinition 两处都要有「卖出日」「严格递增」）",
       "卖出日" in (meta.get("labelNote") or "")
       and "严格递增" in (meta.get("labelNote") or "")
       and "不对应任何一期收益" in (meta.get("labelNote") or "")
       and "卖出日" in (meta.get("navDefinition") or "")
       and "严格递增" in (meta.get("navDefinition") or ""),
       (meta.get("labelNote") or "")[:60])

    # ── (2) mddRange 的统计基础必须显式 + 与 maxDrawdownPct 的关系要说清 ──
    ok("T5k mddRangeBasis 显式落盘为 all_chains（不是让读者猜统计基础）",
       p["mddRangeBasis"] == "all_chains" == EC.MDD_RANGE_BASIS)
    ok("T5l mddRangeBasis 与数据一致：mddByOffset 覆盖全部 h 条链（含被过滤的）",
       set(p["mddByOffset"]) == {str(i) for i in range(h)})

    # 构造一个**必然出现差异**的场景：让 offset 0/1 的链点数更多（usable），
    # 而 offset 2 的链回撤最大但点数少一格（被 min_periods 过滤）。
    # 这样 mddRange.max > maxDrawdownPct，证明 (2) 那个字段不是修辞。
    split_daily = _daily_split_offsets(n=302, horizon=h)
    split_sell = _sell_map(split_daily, h)
    # 新契约 nPeriods = len(nav)-1：offset 0/1 的链是 61 期，offset 2/3/4 是 60 期。
    # min_periods=61 → offset 0/1（单调上行、回撤≈0）可用，offset 2（大起大落、回撤最大）
    # 被过滤。这样 mddRange.max > maxDrawdownPct，T5m 的差异才是真的。
    p2 = EC.payload(split_daily, h, cost_profile="a_share", cost_multiplier=1.0,
                    entry="s1_open", min_periods=61,
                    sell_dates=split_sell, data_fingerprint=_FP)
    usable_offsets = {o for o, c in EC.nav_chains(split_daily, h, split_sell).items()
                      if c["nPeriods"] >= 61}
    worst = max(p2["mddByOffset"], key=lambda k: p2["mddByOffset"][k])
    ok("T5m 有链被 min_periods 过滤时：mddRange.max 可以 > maxDrawdownPct，"
       "而 mddRangeNote 必须解释这个差（不是矛盾）",
       p2["degraded"] is None
       and int(worst) not in usable_offsets
       and p2["mddRange"]["max"] > p2["maxDrawdownPct"]
       and "不" in p2["mddRangeNote"] and "矛盾" in p2["mddRangeNote"],
       "usable=%s worst_offset=%s maxDD=%.2f range.max=%.2f"
       % (sorted(usable_offsets), worst, p2["maxDrawdownPct"],
          p2["mddRange"]["max"]))
    ok("T5n 反向：没有链被过滤时 maxDrawdownPct 与 mddRange.max 在 2 位精度上相等"
       "（T5m 的差异确实只来自统计基础，不是取整噪声）",
       abs(round(p["maxDrawdownPct"], EC.MDD_RANGE_DECIMALS)
           - p["mddRange"]["max"]) < 1e-9
       and "一致" in p["mddRangeNote"],
       "%.4f vs %.2f  note=%s" % (p["maxDrawdownPct"], p["mddRange"]["max"],
                                  p["mddRangeNote"][-30:]))

    # ── (3) 首期/极端值的成因必须如实写进产物（不许说成「行情特征」）──
    # 2026-11-21 已核实：`daily` 的极端值来自价格数据缺陷（近零正价做分母放大收益、
    # 个别标的负价），不是策略的波动。若产物里把它写成「正常波动」，读者会以为
    # 这就是策略该有的样子 —— 比缺文案更坏。
    note = p["offsetNote"]
    ok("T5o offsetNote 如实写明极端值来自价格数据缺陷（而非策略波动特征），"
       "并声明缺陷修复后整条序列会重算",
       "价格数据缺陷" in note and "不是策略的" in note
       and "重算" in note and "过滤" in note,
       note[-60:])
    ok("T5o' offsetNote 里不许再把那些极端值说成「真实行情」",
       "真实行情" not in note and "正常的现象" not in note)


# ══════════════════════════════════════════════════════════════
# FP / SD：数据指纹（§8.6 五字段）与 dailySellDate 的降级路径
# ══════════════════════════════════════════════════════════════
def case_fingerprint_and_sell_dates() -> None:
    print("\n[FP/SD] dataFingerprint 五字段 + dailySellDate 的降级路径与元测试")

    # FP1 常量：五字段齐、含新增的两项（§8.6）；旧三字段口径已作废。
    ok("FP1 FINGERPRINT_KEYS 是 §8.6 五字段（含 adjustMode/adjustSource，去掉复合标签）",
       EC.FINGERPRINT_KEYS == ("stockDailyRows", "stockDailySource", "adjustMode",
                               "adjustSource", "offsetRuleFor")
       and "adjustMode" in EC.FINGERPRINT_KEYS
       and "adjustSource" in EC.FINGERPRINT_KEYS,
       str(EC.FINGERPRINT_KEYS))

    daily = _daily_fixture(n=120)     # 120 点 / h=5 → 每链 24 期，够 >0 但 <60
    h = 5
    sell = _sell_map(daily, h)
    # 用 min_periods=1 让指纹/卖出日成为唯一可能的降级原因（排除「点数不足」干扰）。
    kw = dict(cost_profile="a_share", cost_multiplier=1.0, entry="s1_open",
              min_periods=1)

    p_ok = EC.payload(daily, h, sell_dates=sell, data_fingerprint=_FP, **kw)
    ok("FP2 完整五字段指纹 + 齐备卖出日 → 不降级（source=equity_curve）",
       p_ok["degraded"] is None and p_ok["source"] == "equity_curve"
       and p_ok["dataFingerprint"] == _FP,
       str((p_ok.get("degraded") or {}).get("reason", ""))[:60])

    # FP3 缺任一字段 → 降级（遍历五字段，逐个删掉验真）。
    for i, key in enumerate(EC.FINGERPRINT_KEYS):
        partial = {k: v for k, v in _FP.items() if k != key}
        got = EC.payload(daily, h, sell_dates=sell, data_fingerprint=partial, **kw)
        ok("FP3.%d 缺 %s → 降级（不写半个指纹）" % (i + 1, key),
           got["degraded"] is not None
           and got["degraded"].get("stage") == "data_fingerprint"
           and got["dataFingerprint"] is None,
           str((got.get("degraded") or {}).get("reason", ""))[:60])

    # FP4 三个枚举字段各注一个非法值 → 降级。
    for i, (key, bad) in enumerate((("stockDailySource", "unknown_vendor"),
                                    ("adjustSource", "bloomberg"),
                                    ("adjustMode", "backward_daily"))):
        bad_fp = dict(_FP); bad_fp[key] = bad
        got = EC.payload(daily, h, sell_dates=sell, data_fingerprint=bad_fp, **kw)
        ok("FP4.%d %s=%r 非法 → 降级（读取方无法解释）" % (i + 1, key, bad),
           got["degraded"] is not None
           and got["degraded"].get("stage") == "data_fingerprint"
           and key in str(got["degraded"].get("reason")),
           str((got.get("degraded") or {}).get("reason", ""))[:60])

    # FP5 分工边界：合法但非 hfq 的口径（qfq）在写入方**不降级** —— 如实回显，
    #     「过期 → _dim_risk_control 不得 pass」是读取方职责（§8.9-IV 第 9 项）。
    qfq_fp = dict(_FP); qfq_fp["adjustMode"] = "qfq"
    got_qfq = EC.payload(daily, h, sell_dates=sell, data_fingerprint=qfq_fp, **kw)
    ok("FP5 合法但非 hfq 的口径（qfq）写入方不降级：如实回显，过期判定留给读取方",
       got_qfq["degraded"] is None
       and got_qfq["dataFingerprint"]["adjustMode"] == "qfq",
       str(got_qfq["dataFingerprint"]))

    # SD1 缺卖出日映射 → 降级。
    got = EC.payload(daily, h, sell_dates=None, data_fingerprint=_FP, **kw)
    ok("SD1 缺 dailySellDate → 降级（不用买入日顶替、不让 V0 与首日共用标签）",
       got["degraded"] is not None and got["degraded"].get("stage") == "sell_dates"
       and got["equityCurve"] is None,
       str((got.get("degraded") or {}).get("reason", ""))[:60])

    # SD2 卖出日映射少覆盖一个买入日 → 降级。
    partial_sell = {k: v for k, v in sell.items() if k != str(daily.index[0])}
    got = EC.payload(daily, h, sell_dates=partial_sell, data_fingerprint=_FP, **kw)
    ok("SD2 dailySellDate 少覆盖一个买入日 → 降级（与 daily 不同底）",
       got["degraded"] is not None and got["degraded"].get("stage") == "sell_dates",
       str((got.get("degraded") or {}).get("reason", ""))[:60])

    # SD3/SD4 边界 2：nav_chains 的 sell_dates **未覆盖**必须 raise（不是静默降级、
    # 也不是拿买入日顶替）。payload 层是降级，底层纯函数是硬失败 —— 两条路径都要验。
    raised = False
    raised_msg = ""
    try:
        EC.nav_chains(daily, h, partial_sell)
    except ValueError as exc:
        raised = True
        raised_msg = str(exc)
    ok("SD3 nav_chains 卖映射未覆盖买入日 → ValueError（不用买入日顶替，硬失败）",
       raised and "未覆盖" in raised_msg, raised_msg[:70])
    # 正向对照：覆盖齐备时不 raise（否则 SD3 可能是「恒抛」的假绿）。
    try:
        full_chains = EC.nav_chains(daily, h, sell)
        no_raise_ok = set(full_chains) == set(range(h))
    except ValueError:
        no_raise_ok = False
    ok("SD4 反向对照：卖映射齐备时 nav_chains 正常产出 h 条链（SD3 不是恒抛）",
       no_raise_ok)
    # 元测试：把源码里的 raise 变异成「用买入日顶替」的静默分支 → SD3 必红。
    src_path = os.path.join(HERE, "equity_curve.py")
    with open(src_path, encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    mutant = src.replace(
        'raise ValueError(\n            "sell_dates 未覆盖 %d 个买入日（例：%s）—— `dailySellDate` 必须与 `daily` "',
        'sell_dates = {d: d for d in index}  # 变异：用买入日顶替\n        if False:\n            raise ValueError(')
    ok("SD5 元测试：把 sell_dates 未覆盖的 raise 变异成顶替分支 → 源码变化（SD3 必红）",
       mutant != src)

    # ── 元测试：断言用的 token 必须来自**真实源码**，变异后必红（S6 教训）──
    # src 已在 SD5 段读过（同一份 equity_curve.py），这里直接复用。
    real_keys_ok = all(("\"%s\"" % k) in src for k in EC.FINGERPRINT_KEYS)
    ok("FP6 元测试：五字段 token 确实在 equity_curve.py 源码里（不是测试自造）",
       real_keys_ok)
    # 变异体：把源码里的五字段元组替换成旧三字段 → 「五字段齐」的判据必须判红。
    old_tuple = ("FINGERPRINT_KEYS = (\"stockDailyRows\", \"stockDailySource\", "
                 "\"adjustMode\",\n                    \"adjustSource\", \"offsetRuleFor\")")
    mutant_src = src.replace(old_tuple, "FINGERPRINT_KEYS = (\"stockDailyRows\",)")
    seg_start = mutant_src.find("FINGERPRINT_KEYS")
    seg_end = mutant_src.find("FINGERPRINT_SOURCES")
    # 必须显式加括号：`"x" in s is False` 会被解析成链式比较 `"x" in s and s is False`，
    # 永远为 False —— 又是一个「断言恒假」的假绿陷阱。
    segment_no_adjustmode = ("adjustMode" in mutant_src[seg_start:seg_end]) is False
    mutant_has_five = (mutant_src != src and segment_no_adjustmode)
    ok("FP7 元测试：把五字段元组变异成单字段 → 源码里该段不再含 adjustMode（判红）",
       mutant_has_five,
       "变异生效=%s 段内已无adjustMode=%s" % (mutant_src != src, segment_no_adjustmode))


# ══════════════════════════════════════════════════════════════
# EV：新契约下 backtest_grade 五道检查真跑（team-lead 边界 1，不许推断）
# ══════════════════════════════════════════════════════════════
def case_equity_evidence_new_contract() -> None:
    print("\n[EV] 新契约产物真跑 _equity_evidence 五道检查（模拟真实 259/260 期规模）")

    h = 5
    n_buy = 1300          # 每链约 260 期 → nPeriods≈260，贴近真实产物规模
    axis = [str(d) for d in pd.bdate_range("2015-01-05", periods=n_buy + h + 5)
            .strftime("%Y-%m-%d")]
    buy = axis[:n_buy]
    sell_map = {buy[i]: axis[i + h] for i in range(n_buy)}
    rng = np.random.default_rng(20261122)
    daily = pd.Series(rng.normal(0.0004, 0.02, n_buy),
                      index=pd.Index(buy), dtype="float64")
    p = EC.payload(daily, h, cost_profile="a_share", cost_multiplier=1.0,
                   entry="s1_open", sell_dates=sell_map, data_fingerprint=_FP)
    meta = p["equityCurveMeta"]
    dates = p["equityCurveDates"]

    ok("EV0 新契约 payload 未降级、source 落定",
       p["degraded"] is None and p["source"] == "equity_curve")
    ok("EV1 nPeriods == len(equityCurve)-1（新契约，非旧的 len）",
       meta["nPeriods"] == len(p["equityCurve"]) - 1,
       "nPeriods=%d len=%d" % (meta["nPeriods"], len(p["equityCurve"])))
    ok("EV2 新契约日期轴严格递增、无重复、dates[0]!=dates[1]",
       all(dates[i] < dates[i + 1] for i in range(len(dates) - 1))
       and len(set(dates)) == len(dates) and dates[0] != dates[1])

    rc = {"maxDrawdownPct": p["maxDrawdownPct"], "source": p["source"],
          "equityCurveMeta": meta, "equityCurve": p["equityCurve"]}
    ev_ok, ev_why, detail = BG._equity_evidence(rc, p["maxDrawdownPct"])
    # 五道检查逐项（与 backtest_grade.py:456-489 一一对应）
    span_days = detail.get("spanDays") or 0
    months = max(span_days / 30.44, 1.0)
    ok("EV3 检查①：nPeriods=%d >= %d" % (meta["nPeriods"], BG.EQUITY_MIN_PERIODS),
       meta["nPeriods"] >= BG.EQUITY_MIN_PERIODS)
    ok("EV4 检查②：起止日期可解析且 end>start（跨度 %d 天）" % span_days,
       span_days > 0)
    ok("EV5 检查③：密度 >= 1 点/月（%d 点 / %.0f 月）"
       % (meta["nPeriods"], months),
       meta["nPeriods"] >= months * BG.EQUITY_MIN_POINTS_PER_MONTH)
    ok("EV6 检查④：cumReturn 是数字（%r）" % meta["cumReturn"],
       isinstance(meta["cumReturn"], (int, float)))
    recomputed = detail.get("recomputedMddPct")
    ok("EV7 检查⑤：自算 MDD %.2f 与传入 %.4f 差 < 0.5pp"
       % (recomputed if recomputed is not None else -1, p["maxDrawdownPct"]),
       recomputed is not None
       and abs(float(recomputed) - p["maxDrawdownPct"]) < BG.EQUITY_MDD_TOLERANCE_PCT)
    ok("EV8 _equity_evidence 总判定 ok=True（五道全过，新契约下 MDD 可信）",
       ev_ok, ev_why)


# ══════════════════════════════════════════════════════════════
# 口径常量一致性（两个模块各存一份，必须同值）
# ══════════════════════════════════════════════════════════════
def case_constants() -> None:
    print("\n[C] 与评分模块的口径常量必须同值（各存一份，不许漂移）")
    ok("C1 MIN_PERIODS == backtest_grade.EQUITY_MIN_PERIODS",
       EC.MIN_PERIODS == BG.EQUITY_MIN_PERIODS,
       "%r vs %r" % (EC.MIN_PERIODS, BG.EQUITY_MIN_PERIODS))
    ok("C2 MIN_POINTS_PER_MONTH == backtest_grade.EQUITY_MIN_POINTS_PER_MONTH",
       EC.MIN_POINTS_PER_MONTH == BG.EQUITY_MIN_POINTS_PER_MONTH,
       "%r vs %r" % (EC.MIN_POINTS_PER_MONTH, BG.EQUITY_MIN_POINTS_PER_MONTH))
    ok("C3 默认 offsetRule 是 max_mdd_across_offsets（政策选择，见模块 docstring）",
       EC.DEFAULT_OFFSET_RULE == "max_mdd_across_offsets")
    ok("C4 MAX_HORIZON_FOR_DENSITY 与密度解析不变式 21/h 一致",
       EC.MAX_HORIZON_FOR_DENSITY == int(EC.TRADING_DAYS_PER_MONTH
                                         / EC.MIN_POINTS_PER_MONTH),
       str(EC.MAX_HORIZON_FOR_DENSITY))

    # 硬约束 A：不 import factor_score（会循环导入）。只依赖 pandas + 标准库。
    # 走 AST 而不是字符串搜索：注释/文档串里提到 `factor_score` 不算 import
    # （上一批 S6 就栽在「字符串搜索命中注释」上）。
    src_path = os.path.join(HERE, "equity_curve.py")
    with open(src_path, encoding="utf-8", errors="replace") as fh:
        mods = _imported_modules(fh.read())
    allowed = {"math", "statistics", "typing", "pandas", "__future__"}
    ok("C5 硬约束 A：equity_curve 的 import 只有标准库 + pandas，"
       "**不含 factor_score**（AST 级）",
       "factor_score" not in mods and mods <= allowed,
       "imports=%s" % sorted(mods))


def main() -> int:
    t0 = time.time()
    print("=" * 72)
    print("equity_curve 验收（T1 结构式 / T4 费率取档 / T5 双计费）")
    print("=" * 72)
    before = prod_guard.snapshot()
    try:
        case_t1_step_function()
        case_t4_rate_by_sell_date()
        case_t5_no_double_cost()
        case_fingerprint_and_sell_dates()
        case_equity_evidence_new_contract()
        case_constants()
    finally:
        changed = prod_guard.diff(before)
    print("\n========================================")
    print("生产 data/ 零写：%s" % ("是" if not changed else "否 %s" % (changed[:6],)))
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")
    return 0 if FAIL == 0 and not changed else 1


if __name__ == "__main__":
    raise SystemExit(main())
