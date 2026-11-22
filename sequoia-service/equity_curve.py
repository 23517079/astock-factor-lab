#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""equity_curve — 把「逐买入日 h 日净收益」串成**非重叠**净值链，产出 `riskControl` 段。

设计依据：`docs/净值序列设计.md`（arch-equity，2026-11-21）。字段名一律以该文档
§4.1 为准，本模块不自造字段。

这个模块解决什么
----------------
`trade_cost.paper_trade` 早就算出了一条 Series `daily`：index=买入日，value=该日
Top-N 等权组合的**扣费后 h 日净收益**。它在 `factor_score._json_costed` 落盘时被
`drop` 掉（`factor_score.py:1172, 1181-1183`）。所以这里**不是新算一条链路**，
而是把一个纯函数补上：`(daily, h) -> NAV 链 -> MDD`。

为什么是「间隔持有（stride-h 非重叠）」而不是「逐日重叠」
----------------------------------------------------------
相邻两个买入日的持仓重叠 `h-1` 天。重叠是**标签的属性**，不是净值串接的方式。
若把 h 日收益当 1 日收益天天连乘，等价于宣称「每 5 天赚一次、连赚 N 次」，把时间轴
压缩了 h 倍 —— 同一份 `daily` 实测会得到 **+804,517% / MDD 96.5%** 的荒谬结果。

也**不**采用 `(1+r)^(1/h)-1` 的「折日等效再连乘」：它把 5 天的一次冲击摊成 5 个
`1/5` 次方的小步，人为削平了峰谷 —— 属于「虚假精确」，比错更危险，因为它落在
"看起来合理"的区间里。

`daily` 里只有每个 cohort 的 h 日**终值**，推不出日频路径；要日频净值必须重算一条
1 日标签链路（v2）。所以「日频净值」不是"实现得不够细"，而是当前落盘数据的信息量
不足以定义它。

三条硬约束（改代码前先读）
--------------------------
**A. 不 import `factor_score`（会循环导入）。** 本模块只依赖 `pandas` + 标准库。

**B. `mdd_of` 的口径必须与 `backtest_grade._equity_evidence` 的重算逐字一致**
（`backtest_grade.py:470-475`）：`peak = nav[0]` 起、顺序遍历、`mdd = max((peak-v)/peak)`。
**不能**写成等价的 `nav.cummax()` 形式 —— 那边是 `peak = vals[0]` 起始，所以 `V_0=1.0`
必须进序列。若序列从 `V_1` 起，会有两处偏差：一是「建仓即亏」那段回撤整段消失，
二是 `peak` 的初值从 1.0 变成 `V_1`，此后每个回撤都以首期净值为基准 —— 整条曲线
系统性偏移（方向取决于首期盈亏，不可预测）。评分模块拿 `equityCurve` 重算，
差 >0.5pp 就判 `flag="回撤证据不足"` → provisional → 不出总分。

**C. 净值链只做连乘，绝不再乘任何费率。** `daily` 里的值已经是净收益
（`k` 在 `trade_cost.py:306` 按**卖出日**取过档，最低佣金差额也已扣进 `daily`）。
再乘一次 `k` 就是双计费 —— 由 T5 canary 抓（`nav == prod(1+daily[d_k])`，1e-12）。

禁止清单（写在这里就是为了下次有人想"调一下让曲线好看"时先看到）
--------------------------------------------------------------
不填 0、不内插、不截尾、不定 Winsorize、不为了让 `nPeriods` 过 60 而去改 `h` /
改 `offsetRule` / 改门槛。数据不够就**如实降级**（`degraded.reason` 说清原因），
因为「扭一下让分数好看」和「为了让分数好看而给分」是同一件事。

`offsetRule` 是**政策选择**，必须留痕
------------------------------------
`h=5` 时有 5 条互不相同的链，MDD 分别是 45.64 / 45.93 / 55.94 / 55.89 / 47.26 %。
默认 `max_mdd_across_offsets` 取最大值（当前 55.94%，offset=2）。

🚩 **⚠️ 上面这 5 个数字是在「输入有缺陷」的前提下算出来的**（2026-11-21 核实）：
`daily` 的极端值来自价格数据缺陷（个别标的 2021-2023 段出现负价/近零价，`net_forward`
拿近零正价当分母把收益放大），三期脏数据占了 `meanNet` 的 34.9%。所以它们
**不是策略的真实回撤**，只能当作「这条流水线在有缺陷输入下的输出」。
数据修好后必须整条重算；重算结果可能更难看也可能好看些，**两种都照实落**，
不许拿 `offsetRule` 或任何过滤手段去把数字挪到舒服的位置。

理由：已知 `MDD_采样 <= MDD_真实`（h 日采样看不到持仓期内低点），所以每条链的 MDD
都是真值的**合法下界**；5 个下界里取最大者是**更紧的下界**，仍然合法。取 offset=0
（45.64%）等于在已知另两条链 ≥50% 的情况下主动选一个更弱的界 —— 后果是
`45.64 < 50` → 3 分且**出总分**，而 `55.94 >= 50` → **`verdict="abandon"` 且不出总分**。
两种结局的差别不是 3 分，是"有没有 total、结论是 abandon 还是 refine"。
**任何"为了让总分好看而调整 offsetRule"的改动都应被直接否掉。**

产物形态见 `payload()`；数据不足时的降级形态见 `_degraded()`（§4.5）。
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pandas as pd

# 串接方法名（同时进 product 的 `method` 与 `equityCurveMeta.method`）。
# 写成常量是因为它出现在两个地方，改一处忘了另一处会让 `backtest_grade` 的
# 元数据一致性检查看起来"过了"但语义已经不同。
METHOD = "nonoverlap_stride_h"

# ── offset 选择口径 ──
# 默认取「5 条链 MDD 的最大值」并让 `equityCurve` 贴**产出该最大值的那条链**
# （§4.4：贴错链会让重算差 10pp → trusted=False → provisional → 不出总分）。
OFFSET_RULE_MAX_MDD = "max_mdd_across_offsets"
OFFSET_RULE_FIRST = "first_offset"
OFFSET_RULES = (OFFSET_RULE_MAX_MDD, OFFSET_RULE_FIRST)
DEFAULT_OFFSET_RULE = OFFSET_RULE_MAX_MDD

# ── 点数与密度 ──
# 60 点是 `backtest_grade.EQUITY_MIN_PERIODS` 的口径；这里**复制**而不是 import
# （硬约束 A：只依赖 pandas + 标准库）。两处不一致时单测会红（见 tests）。
MIN_PERIODS = 60
# 密度门槛：1.0 点/月（`backtest_grade.EQUITY_MIN_POINTS_PER_MONTH`）。
# 解析不变式：n 点覆盖 n·h 个交易日 ≈ n·h/21 个月 → 密度恒为 21/h。
# 所以「h <= 21」是密度检查能结构性通过的前提，h 更大时必然挂（§4.3）。
MIN_POINTS_PER_MONTH = 1.0
TRADING_DAYS_PER_MONTH = 21.0
MAX_HORIZON_FOR_DENSITY = int(TRADING_DAYS_PER_MONTH / MIN_POINTS_PER_MONTH)

# NAV 保留 4 位小数是安全的（实测重算偏差 ≤8.6e-4 pp，容差 0.5pp）。
# **不要**为省字节省到 2 位：NAV≈1 时相对误差 5e-3，某些链会逼近容差。
NAV_DECIMALS = 4
RATIO_DECIMALS = 4
MDD_RANGE_DECIMALS = 2

# `mddRange` 的**统计基础**：显式写死，不留歧义（读者会拿 `mddRange.max` 与
# `maxDrawdownPct` 直接比，两者口径不同就会看起来自相矛盾）。
#   * `all_chains`    —— 全部 h 条链（含被 `min_periods` 过滤掉的）
#   * `usable_chains` —— 只统计参与决策的那些链
# 选 `all_chains`：`mddByOffset` 本来就要披露全部 offset（§4.1），`mddRange` 是它的
# 摘要，两者必须同底；否则会出现「mddByOffset 里有 5 个值，mddRange 只反映 2 个」。
# 代价是 `mddRange.max` **可能 > `maxDrawdownPct`**（后者只在可用链里取 max），
# 所以必须同时落 `mddRangeNote` 解释这个差，而不是让读者自己猜。
MDD_RANGE_BASIS = "all_chains"

# `dataFingerprint` 的五个必备字段（§8.6 / §8.9-IV，2026-11-21 定案）。
# 少一个就等于「不知道这份数是什么时候、用什么口径算的」—— 比没有指纹更危险，
# 读者会以为核对过了。所以缺字段时**整体拒绝**，不写半个指纹。
# 注意：早一版的 `净值序列设计.md` §2.4.1 只写了三字段、并用 `stockDailySource`
# 复合标签（如 "baostock:hfq"）；那已被 §8.6 明确追加为五字段、拆开来源与口径。
# 以「价格数据缺陷诊断.md §8.6/§8.9-IV + team-lead 放行清单」为准。
FINGERPRINT_KEYS = ("stockDailyRows", "stockDailySource", "adjustMode",
                    "adjustSource", "offsetRuleFor")
# 品牌/来源标签：`stockDailySource` 与 `adjustSource` 用它，新增口径必须同时更新
# 这里与 `docs/价格数据缺陷诊断.md` §8.6，否则写进去的指纹无法被读取方解释。
FINGERPRINT_SOURCES = ("baostock", "tencent", "self")
# 复权口径：`adjustMode` 合法值。§8.6 规则：读取方发现 != "hfq" 即视净值字段过期。
FINGERPRINT_ADJUST_MODES = ("hfq", "qfq", "raw")

# `equityCurveDates` 的标签语义（§2.3 契约，2026-11-21 修订）。
# 旧做法是让 `V_0` 与首个采样日共用同一个日期标签，长度能对上，
# 但那会让 ① QA 写不出「严格递增」断言、② 画图时 V_0 与 V_1 重叠、
# ③ 日后无法回答「第 k 个点是哪天成交的」。现契约要求**每个标签都是独立交易日**：
#   dates[0]     = 首个买入日（该日**开盘前**的 1.0 基准，不对应任何一期收益）
#   dates[k] k≥1 = 第 k 期的**卖出日**（来自 `paper_trade` 的 `dailySellDate`）
# 因此需要 `paper_trade` 额外返回 `{买入日: 卖出日}` —— 这个映射它本来就要算
# （`fwd = close[d+h]/open[d+1]-1` 的平仓日），只是以前没返回。
LABEL_NOTE = ("equityCurveDates[0] 是首个买入日、表示该日**开盘前**的基准点 1.0"
              "（不对应任何一期收益）；dates[k]（k≥1）是第 k 期的**卖出日**。"
              "整条日期轴严格递增、无重复标签，每个日期都能在 stock_daily 里核对到。")

# 「这份 MDD 是不是脏数据算出来的」——必须随产物走，否则半年后没人答得上来。
# 与 `dataFingerprint` 分工不同：指纹管「这份数是什么时候的」，本注释管「输入脏不脏」。
DIRTY_INPUT_NOTE = (
    "本 MDD 的输入 daily 中 34.9% 的 meanNet 来自三期脏数据"
    "（2021-03-10 / 2021-03-24 / 2021-05-20，见 docs/价格数据缺陷诊断.md §6.2）。"
    "该数字只在「当前代码会输出什么」的意义上有效，**不是策略风险特征**；"
    "价格口径修复后必然重算。")


# ══════════════════════════════════════════════════════════════
# MDD
# ══════════════════════════════════════════════════════════════
def _mdd_detail(nav: Sequence[float]) -> Dict[str, Any]:
    """最大回撤与它的峰/谷下标（**唯一实现**，`mdd_of` 也走这里）。

    逐字对齐 `backtest_grade.py:470-475`：

        peak = vals[0]
        calc = 0.0
        for v in vals:
            peak = max(peak, v)
            if peak > 0:
                calc = max(calc, (peak - v) / peak * 100.0)

    注意 `peak` 的初值是 `nav[0]` 而不是 `-inf` 也不是 `nav.cummax()`：
    序列必须以 `V_0 = 1.0` 开头，这样「第一笔就亏」也会被记成回撤。

    Args:
        nav: 净值序列（升序，`nav[0]` 是建仓前基准）。

    Returns:
        `{"mddPct", "peakIndex", "troughIndex"}`；空序列返回全 0 / None。
    """
    if not nav:
        return {"mddPct": 0.0, "peakIndex": None, "troughIndex": None}
    peak = float(nav[0])
    peak_i = 0
    best = 0.0
    best_peak_i = 0
    best_trough_i = 0
    for i, raw in enumerate(nav):
        v = float(raw)
        if v > peak:
            peak = v
            peak_i = i
        if peak > 0:
            dd = (peak - v) / peak
            if dd > best:
                best = dd
                best_peak_i = peak_i
                best_trough_i = i
    return {"mddPct": best * 100.0,
            "peakIndex": best_peak_i,
            "troughIndex": best_trough_i}


def mdd_of(nav: Sequence[float]) -> float:
    """最大回撤（百分点）。口径见 `_mdd_detail`，必须与评分模块的重算一致。

    Args:
        nav: 净值序列；`nav[0]` 应为 1.0（建仓前基准）。

    Returns:
        `0.0 <= mdd <= 100.0`。空序列返回 0.0（无法计算，但不抛 —— 调用方已在
        `payload()` 里做过非空检查）。
    """
    return float(_mdd_detail(nav)["mddPct"])


# ══════════════════════════════════════════════════════════════
# 净值链
# ══════════════════════════════════════════════════════════════
def nav_chains(daily: pd.Series, horizon: int,
               sell_dates: Mapping[str, str]) -> Dict[int, Dict[str, Any]]:
    """把逐买入日净收益按步长 `horizon` 取样，串成 `horizon` 条互不重叠的净值链。

    公式（§2.3）：

        d_k = dates[offset + k*h]                k = 0..K-1   （买入日）
        V_0 = 1.0                                （建仓前净值，作为 MDD 的初始峰）
        V_k = V_{k-1} * (1 + daily[d_k])
        MDD = 100 * max_k (peak_k - V_k) / peak_k

    日期轴（§2.3 修订版，**不允许重复标签**）：

        nav/dates 各有 K+1 个元素
        dates[0]     = d_0，即首个买入日（该日**开盘前**的 1.0 基准）
        dates[k] k≥1 = 第 k 期的**卖出日** = sell_dates[d_{k-1}]

    为什么卖出日必须由调用方传进来：`daily` 的键是**买入日**（`trade_cost.paper_trade`
    的 `for d in dates`），卖出日（`d+h`）只有它算得出来。早期版本为了凑等长，让
    `V_0` 与首个买入日共用同一个标签）—— 长度对得上，但
    ① 写不出「严格递增」断言、② 画图时 V_0 与 V_1 重叠、③ 事后无法回答
    「第 k 个点是哪天成交的」。所以现在要求显式映射。

    Args:
        daily: index=买入日（升序），value=该日 Top-N 等权组合的**扣费后** h 日净收益。
        horizon: 持有期（交易日），必须 >= 1。
        sell_dates: `{买入日: 卖出日}`，即 `paper_trade(...)["dailySellDate"]`。
            **必须覆盖 `daily` 的每一个买入日** —— 缺一个就说明链路契约破了，
            直接 `ValueError`，不用买入日顶替（顶替等于让"卖出日"重新变得不可信）。

    Returns:
        `{offset: {"dates", "nav", "cumReturn", "mddPct", "mddPeak", "mddTrough",
        "nPeriods"}}`。只包含至少有一个采样点的 offset。
        `nav`/`dates` 是**未取整**的原始值（取整发生在 `payload()`），
        这样 T5 才能用 1e-12 容差验证「没有二次扣费」。
        `nPeriods` = 期数 = 收益个数 = `len(nav) - 1`（**不含** `V_0`），
        与 §2.3 的 `len(equityCurve) == nPeriods + 1` 同口径。

    Raises:
        TypeError: `daily` 不是 `pd.Series`（这是调用方契约破损，不该静默）。
        ValueError: `horizon < 1`，或 `sell_dates` 未覆盖某个买入日。
    """
    if not isinstance(daily, pd.Series):
        raise TypeError("nav_chains 的 daily 必须是 pd.Series，收到 %s"
                        % type(daily).__name__)
    h = int(horizon)
    if h < 1:
        raise ValueError("horizon 必须 >= 1，收到 %r" % (horizon,))

    index = [str(d) for d in daily.index]
    missing = [d for d in index if d not in sell_dates]
    if missing:
        raise ValueError(
            "sell_dates 未覆盖 %d 个买入日（例：%s）—— `dailySellDate` 必须与 `daily` "
            "同底；不覆盖就无法给出契约要求的卖出日标签，**不用买入日顶替**"
            % (len(missing), ", ".join(missing[:5])))

    values = [float(v) for v in daily.to_numpy()]
    chains: Dict[int, Dict[str, Any]] = {}
    for offset in range(h):
        sample_dates = index[offset::h]
        sample_values = values[offset::h]
        if not sample_dates:
            continue
        nav: List[float] = [1.0]
        for r in sample_values:
            nav.append(nav[-1] * (1.0 + r))
        nav_dates: List[str] = [sample_dates[0]]
        nav_dates.extend(str(sell_dates[d]) for d in sample_dates)
        detail = _mdd_detail(nav)
        chains[offset] = {
            "dates": nav_dates,
            "nav": nav,
            "cumReturn": nav[-1] - 1.0,
            "mddPct": float(detail["mddPct"]),
            "mddPeak": nav_dates[int(detail["peakIndex"])],
            "mddTrough": nav_dates[int(detail["troughIndex"])],
            # 期数 = 收益个数，不含 V_0。`backtest_grade` 的 `nPeriods` 是这个数。
            "nPeriods": len(nav) - 1,
        }
    return chains


# ══════════════════════════════════════════════════════════════
# 产物段
# ══════════════════════════════════════════════════════════════
def _sampling_note() -> str:
    """采样口径的方向性偏差（每个产物都要带，不许省）。"""
    return ("h 日采样净值：持仓期内低点不可见，MDD 是真实日频 MDD 的下界"
            "（系统性偏低 → 评分偏乐观）。不可用于回答「20% 算不算可以上线」。")


def _offset_note() -> str:
    """offset 之间为什么不一样（防止有人把 cumReturn 当风险指标读）。

    ⚠️ 2026-11-21 **已核实**：`daily` 里的极端值不是策略的波动特征，是**价格数据缺陷**。
    成因链：`601919` 等标的在 2021-2023 段出现负价/近零价（同一天 `high=0.425` 而
    `low=-0.613`、`close=-0.590`），`net_forward` 拿**近零正价当分母**时把收益放大成
    `+2006%` 那一类值；这类样本进了 Top-N 就会单期拉爆整条累计收益。主板 1764 个
    「物理不可能」格子 / 674 只票受影响（占 5030 只的 13%），三期脏数据占了 `meanNet`
    的 34.9%。所以：

      * 本段只做**结构披露**（入不入首期会显著改变 cumReturn），并把成因写进产物 ——
        读产物的人必须知道这条曲线的前提已经破了；
      * **不在本模块做任何过滤 / winsorize / 截尾**：修复发生在数据层。修好数据后
        `mddByOffset` / `cumReturnByOffset` 会整体重算，结果可能比现在难看、也可能
        好看些，两种都照实落。为了绕开坏数据去改 offsetRule 或加过滤，等于拿数据
        去凑分数 —— 本项目最反对的那件事。
    """
    return ("h 条链是同一策略在 h 个不同起始偏移下的同口径结果；跨 offset 一致性说明"
            "回撤位置不是抽样噪声。但 cumReturn 不可当风险指标读：它几乎是一个"
            "「是否包含首期单点」的指示变量。⚠️ 已知输入缺陷：daily 的极端值来自"
            "**价格数据缺陷**（近零正价做分母放大收益，个别标的出现负价），不是策略的"
            "波动特征；该缺陷修复后整条序列会重算，本曲线的前提随之改变。"
            "本模块不做任何过滤——修复在数据层。")


def _not_covered(cost_profile: str, cost_multiplier: float) -> List[str]:
    """未覆盖项。**必须**让读者知道这条曲线不是主判定口径（§2.6）。"""
    items = [
        "分层冲击成本口径的净值曲线未做（v1 只有统一费率基线；分层倍率是主观压力"
        "参数，不是监管费率，不能当基线喂进硬否决门槛）",
        "日频（逐日 mark-to-market）回撤未做：当前是 h 日采样，MDD 系统性偏低",
        "一字涨跌停不可买仅按 T+1 volume<=0 剔除，未做涨跌停判定",
        "h 日采样看不到持仓期内低点；samplingNote 里的方向性偏差不可消除",
    ]
    if float(cost_multiplier) == 1.0:
        items.append("×2 成本压力（costSensitivity.doubled）下的净值曲线未做："
                     "本曲线是 ×1 基线")
    return items


def _skeleton(*, top_n: int, horizon: int, entry: str, cost_profile: str,
              cost_multiplier: float, offset_rule: str,
              data_fingerprint: Optional[Mapping[str, Any]] = None
              ) -> Dict[str, Any]:
    """描述性字段（降级时也保留：它们说的是「本该是什么」，不是「算出了什么」）。

    `dataFingerprint` 是**输入的回显**，不是算出来的量 → 降级时也保留：它说的是
    「这份净值链是针对哪一版数据算的」，降级时同样需要这个信息来定位问题。
    """
    return {
        "maxDrawdownPct": None,
        "source": None,
        "basis": ("walk-forward 综合分 Top-%d 等权、非重叠 h 日一期、"
                  "统一费率扣费后净值" % int(top_n)),
        "method": METHOD,
        "offsetRule": offset_rule,
        "decidedOffset": None,
        "horizon": int(horizon),
        "entry": str(entry),
        "top": int(top_n),
        "costProfile": str(cost_profile),
        "costMultiplier": float(cost_multiplier),
        "equityCurveMeta": None,
        "equityCurve": None,
        "equityCurveDates": None,
        "mddByOffset": {},
        "mddRange": None,
        "mddRangeBasis": MDD_RANGE_BASIS,
        "cumReturnByOffset": {},
        "dataFingerprint": (dict(data_fingerprint)
                            if isinstance(data_fingerprint, Mapping) else None),
        "offsetNote": _offset_note(),
        "notCovered": _not_covered(cost_profile, cost_multiplier),
        "degraded": None,
    }


def _degraded(base: Dict[str, Any], reason: str, stage: str) -> Dict[str, Any]:
    """如实降级：所有计算出来的字段一律 None，`degraded` 说清在哪一步、为什么。

    `source` 也置 None —— 降级时没有任何净值曲线可信，「声明来自 equity_curve」
    会误导。`maxDrawdownPct=None` 让 `_dim_risk_control` 走 `score=None` 分支
    （风险维度没测，不是"测了很差"）。
    """
    out = dict(base)
    out["degraded"] = {"stage": stage, "reason": reason}
    # 指纹阶段降级时，**回显的半个指纹也要清掉**：降级理由明写「不写半个指纹」，
    # 若产物里仍留着缺字段的 dataFingerprint，就是自相矛盾 —— 读者看到指纹非空
    # 会以为核对过了。其余阶段（如 daily 类型错）指纹是完整的，保留它反而有助定位。
    if stage == "data_fingerprint":
        out["dataFingerprint"] = None
    return out


def payload(daily: Any, horizon: int, *, cost_profile: str, cost_multiplier: float,
            entry: str, sell_dates: Any = None,
            data_fingerprint: Any = None,
            min_periods: int = MIN_PERIODS, top_n: int = 10,
            offset_rule: str = DEFAULT_OFFSET_RULE) -> Dict[str, Any]:
    """产出 `factor_score.json` 顶层 `riskControl` 段（§4.1 的确切字段）。

    Args:
        daily: `validate_costed(...)["daily"]`，index=买入日、value=扣费后 h 日净收益。
        horizon: 持有期。
        cost_profile: 成本档位（回显）。
        cost_multiplier: 成本倍数（回显）。
        entry: 建仓价口径（回显）。
        sell_dates: `validate_costed(...)["dailySellDate"]`，`{买入日: 卖出日}`。
            **必需**：`equityCurveDates` 的每个标签都要能被 `stock_daily` 核成交易日，
            `V_0` 之后的每个点标的是**卖出日**。缺失 → 降级（不用买入日顶替）。
        data_fingerprint: `{"stockDailyRows", "stockDailySource", "adjustMode",
            "adjustSource", "offsetRuleFor"}`（§8.6 五字段）。
            **必需**（§8.6 / §8.9-IV）：没有它，读者无法判断「这份 MDD 是不是脏数据
            算的、用的什么复权口径」。五字段缺一即整体不写（写半个指纹比不写更危险：
            读者会以为核对过了）。`adjustMode != "hfq"` 的过期判定在读取方做。
        min_periods: 净值点数下限（`EQUITY_MIN_PERIODS` 同口径）。
        top_n: 组合只数（回显 + 用于 basis）。
        offset_rule: `"max_mdd_across_offsets"`（默认，见模块 docstring）或
            `"first_offset"`。**这是政策选择，改动必须留痕。**

    Returns:
        `riskControl` 字典。数据不足/不可用时返回降级形态：
        `maxDrawdownPct=None`、`equityCurve=None`、`degraded={stage, reason}`。

    Raises:
        ValueError: `horizon < 1` 或 `offset_rule` 未知 —— 这两个是**代码/配置错误**，
            不是数据问题，静默降级会把 bug 藏起来。
    """
    h = int(horizon)
    if h < 1:
        raise ValueError("payload 的 horizon 必须 >= 1，收到 %r" % (horizon,))
    if offset_rule not in OFFSET_RULES:
        raise ValueError("未知 offset_rule=%r；可用：%s"
                         % (offset_rule, list(OFFSET_RULES)))
    base = _skeleton(top_n=top_n, horizon=h, entry=entry,
                     cost_profile=cost_profile, cost_multiplier=cost_multiplier,
                     offset_rule=offset_rule, data_fingerprint=data_fingerprint)

    # ── 数据指纹必须齐（§8.6 / §8.9-IV）──
    # 五字段缺一 → **整体不写**（`_skeleton` 已按 None 处理），并明确说出来。
    # 写半个指纹比不写更危险：读者会以为「核对过了」。
    # 分工：本函数（写入方）只校验「字段齐 + 枚举值合法」并**如实回显**；
    #   「adjustMode != hfq / source 不一致 → 净值字段过期、_dim_risk_control 不得 pass」
    #   是读取方 backtest_grade 的职责（§8.6 / §8.9-IV 第 9 项），不在这里做 ——
    #   在这里强制拒 qfq 反而丢掉「如实标注脏口径」的能力。
    if data_fingerprint is not None:
        missing_fp = [k for k in FINGERPRINT_KEYS
                      if not isinstance(data_fingerprint, Mapping)
                      or data_fingerprint.get(k) in (None, "")]
        if missing_fp:
            return _degraded(
                base, "dataFingerprint 不完整（缺 %s）—— 五字段 %s 缺一不可；"
                      "不写半个指纹（那会让读者以为核对过了）"
                % ("、".join(missing_fp), "/".join(FINGERPRINT_KEYS)),
                "data_fingerprint")
        bad_fp: List[str] = []
        for key, allowed in (("stockDailySource", FINGERPRINT_SOURCES),
                             ("adjustSource", FINGERPRINT_SOURCES),
                             ("adjustMode", FINGERPRINT_ADJUST_MODES)):
            if str(data_fingerprint.get(key)) not in allowed:
                bad_fp.append("%s=%r（可用：%s）"
                              % (key, data_fingerprint.get(key), "/".join(allowed)))
        if bad_fp:
            return _degraded(
                base, "dataFingerprint 枚举值非法：%s —— 读取方无法解释，等于没有指纹"
                      % "；".join(bad_fp), "data_fingerprint")

    # ── 入口类型断言（§6.3 第 8 条）──
    # `costed["daily"]` 是"顺手留下的内存对象"：将来若有人重构 `validate_costed`
    # 的返回、或把 `_json_costed` 提前应用，这里会静默拿到 dict / None。
    # 所以显式断言后走**降级**，而不是 `try/except` 吞掉 —— 吞掉会让"链路断了"
    # 表现成"这条策略没有回撤数据"，两者该做的动作完全不同。
    if not isinstance(daily, pd.Series):
        return _degraded(base, "扣费验证链没有产出逐期净收益：daily 的类型是 %s，"
                               "不是 pd.Series（链路契约破裂，不是数据不足）"
                         % type(daily).__name__, "type_check")
    if len(daily) == 0:
        return _degraded(base, "扣费验证链没有产出逐期净收益（daily 长度为 0）",
                         "type_check")

    if h > MAX_HORIZON_FOR_DENSITY:
        return _degraded(base, "h=%d > %d：采样密度必然低于 %.1f 点/月（密度上限 = 21/h），"
                               "该 horizon 下无法产出合格的净值曲线；不改 h 去凑点数"
                         % (h, MAX_HORIZON_FOR_DENSITY, MIN_POINTS_PER_MONTH),
                         "horizon")

    # 非有限值必须在连乘前拦下：一个 NaN/inf 会把整条链变成 NaN，而 `nav[-1]`
    # 变成 NaN 后 `cumReturn` 也是 NaN —— 那会被当成"数字"写进产物。
    bad = None
    for d, v in zip(list(daily.index), daily.to_numpy()):
        if not math.isfinite(float(v)):
            bad = (str(d), float(v))
            break
    if bad is not None:
        return _degraded(base, "daily 含非有限值（%s = %r），无法串净值链；"
                               "不 fillna、不插值" % (bad[0], bad[1]), "nonfinite")

    # ── 卖出日映射必须齐（§2.3）──
    # `equityCurveDates[k]` 标的是第 k 期**卖出日**，而 `daily` 的键是买入日。
    # 缺映射就没法给出契约要求的标签；**不用买入日顶替** —— 顶替会让
    # `equityCurveDates[0] == equityCurveDates[1]` 那种含糊标签回来。
    if not isinstance(sell_dates, Mapping) or not sell_dates:
        return _degraded(
            base, "缺少 dailySellDate（{买入日: 卖出日}）—— equityCurveDates 的每个"
                  "标签必须是可被 stock_daily 核对的独立交易日；不用买入日顶替，"
                  "也不让 V0 与首个买入日共用标签", "sell_dates")
    missing_sell = [str(d) for d in daily.index if str(d) not in sell_dates]
    if missing_sell:
        return _degraded(
            base, "dailySellDate 未覆盖 %d 个买入日（例：%s）—— 与 daily 不同底，"
                  "无法给出卖出日标签" % (len(missing_sell),
                                    ", ".join(missing_sell[:5])), "sell_dates")

    chains = nav_chains(daily, h, sell_dates)
    if not chains:
        return _degraded(base, "daily 长度 %d 不足一个采样周期（h=%d），没有可用净值链"
                         % (len(daily), h), "chains")

    # NAV 必须全为正（实测单期最差 -21.92%，NAV 不可能非正）。
    for offset in sorted(chains):
        for i, v in enumerate(chains[offset]["nav"]):
            if not (v > 0.0) or not math.isfinite(v):
                return _degraded(
                    base, "offset=%d 第 %d 个净值点 V=%r 非正/非有限（对应日期 %s）："
                          "净值链不可用；不用 0/内插/截尾顶上"
                    % (offset, i, v, chains[offset]["dates"][i]), "nav_positive")

    usable = {off: ch for off, ch in chains.items()
              if int(ch["nPeriods"]) >= int(min_periods)}
    if not usable:
        longest = max(int(ch["nPeriods"]) for ch in chains.values())
        return _degraded(
            base, "净值期数 N=%d < %d（需 ≥%d·h 个已打分交易日，另加 horizon+预热）；"
                  "数据不够就如实降级，不把 h 调小去凑点数"
            % (longest, int(min_periods), int(min_periods)), "min_periods")

    if offset_rule == OFFSET_RULE_FIRST:
        decided = min(usable)
    else:
        # 取 MDD 最大者；并列时取较小 offset（确定性，不受 dict 顺序影响）。
        decided = min(usable, key=lambda o: (-usable[o]["mddPct"], o))
    chosen = usable[decided]

    nav_out = [round(float(v), NAV_DECIMALS) for v in chosen["nav"]]
    dates_out = list(chosen["dates"])
    cum_return = round(float(chosen["cumReturn"]), RATIO_DECIMALS)

    mdd_by_offset = {str(off): round(float(chains[off]["mddPct"]), RATIO_DECIMALS)
                     for off in sorted(chains)}
    cum_by_offset = {str(off): round(float(chains[off]["cumReturn"]), RATIO_DECIMALS)
                     for off in sorted(chains)}
    mdd_values = list(mdd_by_offset.values())
    mdd_range = {
        "min": round(min(mdd_values), MDD_RANGE_DECIMALS),
        "median": round(float(statistics.median(mdd_values)), MDD_RANGE_DECIMALS),
        "max": round(max(mdd_values), MDD_RANGE_DECIMALS),
    }

    out = dict(base)
    out["maxDrawdownPct"] = round(float(chosen["mddPct"]), RATIO_DECIMALS)
    # source 必须是字面量 "equity_curve"（backtest_grade.MDD_TRUSTED_SOURCE），
    # 否则整条维度 provisional → 不出总分。
    out["source"] = "equity_curve"
    out["decidedOffset"] = int(decided)
    out["equityCurve"] = nav_out
    out["equityCurveDates"] = dates_out
    out["equityCurveMeta"] = {
        # 契约（§2.3）：`len(equityCurve) == len(equityCurveDates) == nPeriods + 1`
        # nPeriods = 期数 = 收益个数，**不含** `V_0`。
        "nPeriods": len(nav_out) - 1,
        "startDate": dates_out[0],
        "endDate": dates_out[-1],
        "cumReturn": cum_return,
        "method": METHOD,
        "frequency": "h=%d 个交易日一点" % h,
        "navDefinition": (
            "V0=1（建仓前基准点，对应 equityCurveDates[0] 该买入日**开盘前**，"
            "不对应任何一期收益）; Vk=V(k-1)*(1+daily[d_k]); d_k=第 k 期买入日; "
            "equityCurveDates[k]（k≥1）= 第 k 期**卖出日**，严格递增、无重复标签"),
        "labelNote": LABEL_NOTE,
        "mddDefinition": "peak=nav[0], 顺序遍历取 max((peak-v)/peak)*100",
        "offset": int(decided),
        "mddPeakDate": chosen["mddPeak"],
        "mddTroughDate": chosen["mddTrough"],
        "samplingNote": _sampling_note(),
        "dirtyInputNote": DIRTY_INPUT_NOTE,
    }
    out["mddByOffset"] = mdd_by_offset
    out["mddRange"] = mdd_range
    out["mddRangeBasis"] = MDD_RANGE_BASIS
    # 注意精度：`mddRange` 保留 2 位、`maxDrawdownPct` 保留 4 位，所以「一致」要在
    # **2 位精度**上判 —— 直接用 1e-9 比会把「32.1115 vs 32.11」误判成不等，
    # 然后在产物里写一句「二者不等」，反而制造出并不存在的矛盾。
    _range_same = (abs(round(float(out["maxDrawdownPct"]), MDD_RANGE_DECIMALS)
                       - float(mdd_range["max"])) < 1e-9)
    out["mddRangeNote"] = (
        "mddRange 的统计基础是 %s（全部 %d 条链，含被 min_periods=%d 过滤掉的）；"
        "maxDrawdownPct 只在可用链里取最大值。本例二者%s"
        % (MDD_RANGE_BASIS, len(mdd_by_offset), int(min_periods),
           "一致（没有链被过滤掉，或被过滤的链不是最差那条）。" if _range_same
           else "不等：有链被 min_periods 过滤掉而它的回撤更大。这不是矛盾，"
                "是两个不同的统计基础 —— 要判风险看 maxDrawdownPct，"
                "要看「数据里出现过最大的回撤」看 mddRange.max。"))
    out["cumReturnByOffset"] = cum_by_offset
    return out
