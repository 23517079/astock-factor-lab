#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backtest_grade — 回测质量 100 分制评分（5 维 × 20 分，纯函数，不写盘）。

方法论来源，以及为什么不能照抄
------------------------------
思路参照 `Wind-Alice/AliceMarket` 的 `skills/backtest-expert/scripts/evaluate_backtest.py`
（5 维各 20 分：样本量 / 每笔期望 / 风控 / 稳健性 / 执行真实度；总分 ≥70 Deploy、
≥40 Refine、<40 Abandon）。**核心哲学照搬：找最不容易坏掉的策略，不是纸上最赚钱的策略。**

但**口径必须重定义**，照抄会得出与我们实际情况相反的结论 —— 三条具体原因见下面
`expectancy` / `robustness` / `execRealism` 的实现注释。最典型的：原版按「可调参数
个数」给稳健性打分（≥8 个直接 0），而我们 9 个因子、9 个人为旋钮会被直接判 0 分 ——
可我们的因子权重是**逐期由数据算出来的**，不是人手调的。按参数个数打分等于
把「用数据而不是用直觉」惩罚成「过拟合」。**旋钮个数已降级为说明项、不占分。**

🚩 红线（本项目唯一不能碰的一条）
--------------------------------
**本评分是诊断工具，不是优化目标。为了让分数从 refine 变 deploy 去调参数，等于自欺。**
这套方法论的全部意义是「加摩擦，看什么还活着」——先加成本、加样本门槛、加滚动验证，
然后看剩下多少。反过来拿分数当目标函数去调参，就是把「抗摩擦测试」变成「拟合测试」，
方向完全错了。看到低分时的正确动作是**记下来并解释为什么**，不是去修分数。
同理：**为了让分数好看而给分，和为了分数去调参是同一件事的两个方向** ——
所以 `execRealism` 把「做了测试」和「测试通过」分开给分。

第二条红线：**缺数据 → `score=None` + `reason`，绝对不许填 0。**
0 分表示「实测很差」，None 表示「没测」。混用会让人以为「风控极差」，实际是
**从没算过最大回撤**——这是一个会诱导人做出错误决策的谎。

当前的真实状态（示例：2026-11-19 19:00 生产 `factor_score.json` 快照）
---------------------------------------------------------------------
  sampleSize  20 / 20   扣费后成交笔数 ≥250（读 `validation.costed.n_trades`）
  expectancy  14 / 20   扣费后每笔净收益落在 (0.5%, 1.5%) 段（读 `validation.costed.meanNet`）
  riskControl None      **产物里没有最大回撤**，也没有胜率/盈亏比
  robustness  10 / 20   年限 + 9 格为正比例 + 最差格点净年化（读 `robustness.*`）
  execRealism 12 / 20   做了分层冲击测试但**没过门槛**（保留率 / t 值都不到 thresholds）
  ─────────────────────
  total       None      关键维度（riskControl）缺失 → 按铁律不给结论

⚠️ 上面**只有档位描述是固定的**（它们是评分规则本身）。具体笔数、收益率、年限
**一律从传入的 `snapshot` 里读**，代码里没有任何一个业务数字是常量 —— 上一版的
注释曾把某次快照的笔数写成示例，结果快照一更新注释就过期，比没有更误导。

关于 riskControl 为什么必须是 None：`factor_rolling.json` 的 70 期只存了 IC，
**IC 的波动不是账户回撤**——IC 是「排序相关性」，回撤是「净值曲线」，
两者之间没有可换算关系（IC 可以天天正、账户照样爆亏）。从 IC 序列反推净值曲线
会引入虚假精确：数字看起来很确定，实际上是无中生有。

设计原则
--------
1. **纯函数**：`grade(snapshot)` 只读入参，不碰磁盘/环境/全局状态（不写盘，可重复调用）。
   `snapshot` 就是 `data/factor_score.json` 的 dict。
2. **可复核**：每个维度都给 `basis`（人话结论）与 `inputs`（用了哪些数、怎么算的），
   并附 `raw`（未经取整的分数）——分数不对时能一眼看出是哪一步算歪的。
3. **缺数据不猜**：拿不到就是 None。绝不「用相近字段凑一个」。
"""
from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = "1"

# 每个维度的满分。5 维 × 20 = 100。
MAX_PER_DIM = 20

# 维度顺序固定（产物字段顺序 = 阅读顺序：先看有没有样本，再看赚不赚钱，再看会不会爆）
DIMENSIONS: Tuple[str, ...] = (
    "sampleSize", "expectancy", "riskControl", "robustness", "execRealism")

# 关键维度：任一缺失则**不给总分和结论**。
# 为什么风控是关键维度：缺风控还给「可上线」结论是危险的 —— 一个高期望高样本、
# 但最大回撤 60% 的策略不该因为「另外四项都不错」而被推荐上线。
CRITICAL_DIMENSIONS: Tuple[str, ...] = ("sampleSize", "expectancy", "riskControl")

# 总分分档（与参照实现一致，用归一化后的 100 分制）
DEPLOY_MIN = 70
REFINE_MIN = 40

# 样本量分段：(下限笔数, 得分)。取自参照实现，唯一改动是底部：
# <30 笔**不是 0 分而是 None** —— 本系统 n<30 时统计量本来就返回 null，
# 「样本不足」和「样本质量差」是两件事，不能混成一个 0。
SAMPLE_BANDS: Tuple[Tuple[int, int], ...] = (
    (250, 20), (100, 15), (50, 10), (30, 5))   # 按下限**降序**
SAMPLE_MIN = 30

# ── 稳健性：锚在「参数扰动的实际结果」上，不数 key ──
# 这一维的原意是「策略对参数不敏感」。那么就该用**扰动后的实际结果**度量：
#   * 年限（0~12）      ：5~10 年线性、≥10 满 —— 覆盖过一轮牛熊才谈得上稳健
#   * 9 格为正的比例（0~4）：网格里有多少格还能赚钱
#   * 最差格点净年化（0~4）：不是看最好的那格，而是看最差的那格还活着没
# 三者 12+4+4 = 20，`MAX_PER_DIM` 不变。
#
# 为什么**不再**按「人为设定的旋钮个数」给分（上一版是 15+5）：
# 我们恒定 9 个旋钮 → 那一档恒定 0 分，等于这一维的上限永远只有 15/20；
# 而且方向是反的 —— 谁加一个更保守的 config 键，分数反而往下掉。
# 数 key 只是「过拟合」的**代理指标**，而且在我们这套机制里代理错了
# （因子权重/方向/选择逐期由数据算出，不是人拍的）。旋钮个数降级为**说明项**，
# 写进 `basis`、不占分。
YEARS_MIN = 5.0
YEARS_FULL = 10.0
YEARS_MAX_SCORE = 12.0
TRADING_DAYS_PER_YEAR = 244.0     # 只在「拿不到起止日期」时用于估算年限
POSITIVE_RATIO_MAX = 4.0          # 9 格为正的比例 → 0~4
WORST_NET_MAX = 4.0              # 最差格点净年化 → 0~4
# 比例 → 分数的斜坡区间：< 0.8 一律 0，0.8~1.0 线性 0→4。
# 为什么斜坡起点是 0.8 而不是 0.5：产物自己的 `robustness.criterion` 就写着
# 「positiveRatio < 7/9 或 min <= -0.02 → weak」，也就是**7/9（0.778）是 fail 线**。
# 我们的子分档必须跟这条门槛同向，否则会出现「产品判 weak、评分却给 1.7 分」的
# 自相矛盾。9 格里只有 9/9 满分、8/9 拿 1.78 —— 「有 1 格在亏」就不该被叫稳健。
POSITIVE_RATIO_RAMP_START = 0.8
WORST_NET_RELATIVE_MIN = 0.5      # 最差格 ≥ 中位数×0.5 才算「没塌」
# 网格最少点数：< 3 格时「比例」与「最差格」两段合计记 None（不给分也不当 0 分）。
# 理由：1~2 格里 positiveRatio 恒为 1.0、worst 恒等于 median，两段必然满分 ——
# 那是「点数不够」而不是「稳健」。3~5 格打 2.5 折、6~8 格打 5 折、≥9 格不打折。
GRID_MIN_POINTS = 3

# ── 稳健性之「人为设定的自由度」清单（**仅用于说明，不计分**）──
# 判定标准：**调它，能不能把一个亏钱的策略变成赚钱的？**
#   能 → INCLUDED（属于可拟合空间，值得写进 basis 让人复核）
#   不能（只改判定的严格度 / 只改工程与运维 / 只改记账口径）→ EXCLUDED
#
# ⚠️ 本清单与 `run_factor_pipeline.DEFAULTS` 的**覆盖关系由单测强制**
# （tests/test_backtest_grade.py::case_dof_inventory）：DEFAULTS 里新增任何键，
# 若既没进 INCLUDED 也没进 EXCLUDED，测试立刻判红 —— 逼人显式归类。
DOF_INCLUDED: Dict[str, str] = {
    # 来自 DEFAULTS：都是「换个值，收益/统计量的数字就变」的口径旋钮
    "horizon": "IC 前瞻期，直接决定每笔持有长度与年化口径",
    "entry": "建仓价口径（T+1 开盘/收盘），决定执行假设与收益标签",
    "minStocks": "逐日横截面最小有效样本，决定哪些天参与统计（放宽会引入薄日极端值）",
    "nwLag": "Newey-West 滞后阶数，直接影响 t 值",
    "nGroups": "分组数，决定多空价差取哪两端",
    "rollStep": "滚动验证期步长，决定期数与样本重叠度",
    "rollSelectWindow": "每期回看窗口，决定因子选择的信息量",
    "weight": "多因子合成权重方式（等权/其它），直接改变组合收益",
    # 不在 DEFAULTS 里、但 step_score 用 config.get(..., 默认值) 读的旋钮
    "weightMode": "逐期权重口径（t_half/equal），直接改变组合收益",
}
DOF_EXCLUDED: Dict[str, str] = {
    # DEFAULTS 里的工程/运维参数：不进入任何回测统计量
    "warmupBars": "工程预热根数（计算因子需要的最少 K 线），不改变统计口径",
    "minSymbolsPerDay": "面板构建期的最小每日标的数（数据清洗阈值）",
    "maxDays": "面板构建的回溯上限（内存/耗时约束）",
    "commitEvery": "批量提交行数（IO 调优）",
    "factorTime": "调度时点（运维参数，不进入统计）",
    "top": "推荐名单只数：只影响展示名单长度，不进入任何统计量",
    "outcomeHorizons": "事后记账的观察期集合（监控口径，不参与回测拟合）",
    "outcomeMinSamples": "账本样本门槛（监控口径）",
    "outcomeUnableLimit": "账本不可判定率阈值（监控口径）",
    "outcomeDeadband": "账本死区（监控口径）",
    "roundTripBps": "账本记账用的往返成本（只影响账本展示，不影响回测扣费）",
    # ── 反自欺门槛：把门槛设严不该被当成「过拟合」惩罚 ──
    # 这几项的共同点：改它们**不能把亏的变成赚的**，只能改变「算不算合格」。
    # 数进自由度等于惩罚「把标准定得更严」，方向是反的。
    "minTrades": "证据门槛的最小成交笔数：只决定 pass/fail 分数线，不改变收益",
    "gateMode": "证据门槛的处置策略（warn/enforce），不改变统计量本身",
    "enforceGate": "同 gateMode，只决定门槛不达标时是否阻断",
    # ── 成本口径：属于「用哪套标准记账」，不是「策略自由度」 ──
    "costProfile": "费率档位口径（a_share 为唯一保守基线）：换表只改记账标准，不改策略",
    "costMultiplier": "成本倍数（1.0/2.0 压力测试）：调高只会更差，无法「调好」",
    # ── 开关类 ──
    "runRobustness": "是否计算稳健性网格，不改变已算出的统计量",
}


# 最大回撤 → 得分（满分 20）。
# ⚠️ 这段曲线**仍是暂定的**：我们的产物里还没有 maxDrawdown，口径需要架构师定稿
# （20% 算不算可以上线？取决于策略类型与杠杆）。没有 `riskControl.maxDrawdownPct`
# 一律返回 None，不会用到这张表；**用到了也要标 provisional、且不出总分**。
#
# 一票否决线（QA P0-3 挖出的悬崖）：上一版 >40% 才给 0 分，于是 55% 回撤还能拿
# 56 分 → refine。原版口径是「≥50% 回撤直接出局」，照此执行。
MDD_BANDS: Tuple[Tuple[float, int], ...] = (
    (10.0, 20), (20.0, 16), (30.0, 12), (40.0, 6), (50.0, 3))   # 按上限**升序**
MDD_VETO_PCT = 50.0        # ≥50% → 直接 0 分（实测很差，不是「没测」）
# 唯一被信任的回撤来源。任何其它来源（暂定曲线 / 外部传入）一律 provisional,
# 而 provisional 时**不出总分**——见 grade() 里的门禁。
MDD_TRUSTED_SOURCE = "equity_curve"

# ── source 只是一条字符串，光靠它解锁总分等于没锁（QA 口子 1）──
# 反例：手写 `{"riskControl": {"maxDrawdownPct": 8, "source": "equity_curve"}}`
# 就能把门禁打开。所以 `source` 必须配**伴随证据** `equityCurveMeta`：
#     {nPeriods, startDate, endDate, cumReturn, method}
# 并且要做三处自洽检查（点数下限 / 起止日期顺序 / 点数密度）。
# 更强的校验：若同时给了 `equityCurve` 净值序列，就**自己重算一遍 MDD**，
# 与传入值不符直接降级（BIZ 上「说得对」不如「算得对」）。
#
# ⚠️ 残留风险（不掩饰）：元数据仍是**声明式**的，能伪造一份自洽的 meta。
# 根治不在这里 —— 要由写产物的那段代码（真正持有净值曲线的一方）来落这个字段，
# 评分模块只能把「伪造成本」提高到「必须编一套自洽的元数据」。
EQUITY_META_REQUIRED: Tuple[str, ...] = (
    "nPeriods", "startDate", "endDate", "cumReturn", "method")
EQUITY_MIN_PERIODS = 60          # 少于 60 个净值点，最大回撤没有统计意义
EQUITY_MIN_POINTS_PER_MONTH = 1.0  # 点数密度下限（逐日/逐周/逐月都满足）
EQUITY_MDD_TOLERANCE_PCT = 0.5   # 重算 MDD 与传入值的容差（百分点）

# ── 结论上限（QA 口子 2）──
# 分数够 deploy，但**已知结论说不行**的情况必须压住：
# 我们的真实结论是「分层冲击成本下检验未通过，这份名单不可用」，
# 那么 execRealism=12（门槛未过）时绝不能给 deploy —— 否则 76 分会被拿去
# 推翻已经做出的判断。cap 不是否决：分数照算，只压结论。
VERDICT_ORDER: Dict[str, int] = {"abandon": 0, "refine": 1, "deploy": 2}
CAP_MAX_REFINE = "refine"
ROBUSTNESS_CAP_MIN = 15          # robustness < 15 → 最高只能 refine

# §8.5 dataSanity 护栏：execRealism 维度的 flag 文案（写入方 _dim_exec_realism 与
# 读取方 _apply_verdict_cap 共用同一个字面量，避免「两边各写一遍、改一处漏一处」）。
DATA_SANITY_FLAG = "数据体检未通过"
# §8.6：读取方期望的数据口径。指纹里 adjustMode != "hfq" 或 adjustSource 不一致
# → 净值字段视为过期，_dim_risk_control 不得给 pass。与 equity_curve 各存一份常量，
# 由 tests 强制同值（本模块不 import equity_curve，保持评分模块零业务耦合）。
EXPECTED_ADJUST_MODE = "hfq"
EXPECTED_ADJUST_SOURCE = "baostock"


# ══════════════════════════════════════════════════════════════
# 小工具
# ══════════════════════════════════════════════════════════════
def _dig(data: Any, *path: str) -> Any:
    """安全的多层取值：任一层缺失/不是 dict 就返回 None（不抛）。"""
    cur: Any = data
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
        if cur is None:
            return None
    return cur


def _first(*values: Any) -> Any:
    """返回第一个「非 None 且非空」的值。"""
    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _as_float(value: Any) -> Optional[float]:
    """转 float；None/空串/非数字 → None（不做 0 兜底，0 是有含义的实测值）。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _round_half_up(value: float) -> int:
    """四舍五入（Python 内置 round 是银行家舍入，0.5 → 0 会让边界很难解释）。"""
    return int(value + 0.5) if value >= 0 else -int(-value + 0.5)


def _parse_date(value: Any) -> Optional[datetime.date]:
    """宽容地解析 'YYYY-MM-DD' / 'YYYY-MM-DD HH:MM' / 'YYYY-MM-DDTHH:MM:SS'。"""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return datetime.date.fromisoformat(value[:10])
    except ValueError:
        return None


def _upper_band_score(value: float, bands: Tuple[Tuple[float, int], ...],
                      floor: int = 0) -> int:
    """**上限表**（band 必须按上限升序）：第一个满足 `value <= 上限` 的档。

    用于「值越大越差」的量（最大回撤）。
    """
    for upper, score in bands:
        if value <= upper:
            return score
    return floor


def _lower_band_score(value: float, bands: Tuple[Tuple[float, int], ...],
                      floor: int = 0) -> int:
    """**下限表**（band 必须按下限降序）：第一个满足 `value >= 下限` 的档。

    用于「值越大越好」的量（成交笔数、样本量）。两张表方向相反，刻意分成两个
    函数 —— 用同一个函数配错方向会静默给出 0 分（第一版就是这么错的）。
    """
    for lower, score in bands:
        if value >= lower:
            return score
    return floor


def _linear(value: float, lo: float, hi: float, out_lo: float, out_hi: float) -> float:
    """把 `value` 从 [lo, hi] 线性映射到 [out_lo, out_hi]（不做区间外截断）。"""
    if hi == lo:
        return out_hi
    ratio = (value - lo) / (hi - lo)
    return out_lo + ratio * (out_hi - out_lo)


def _clamp(value: float, lo: float, hi: float) -> float:
    """夹到 [lo, hi]（分数不允许越界，尤其不允许负分）。"""
    return lo if value < lo else (hi if value > hi else value)


def _dim(score: Optional[int], basis: str, inputs: Dict[str, Any],
         reason: Optional[str] = None, raw: Optional[float] = None,
         flag: Optional[str] = None,
         provisional: Optional[bool] = None) -> Dict[str, Any]:
    """构造一个维度结果（统一形状，避免五处各写一遍容易漏字段）。

    `flag` 是**人读短标**（如「门槛未过」「缺数据」）：将来上页面时读者看到的是
    「12/20 · 门槛未过」而不是裸的「12/20」。全过时为 None（不加噪音）。
    `provisional` 只出现在用到了**未定稿口径**的维度上（当前只有 riskControl
    的暂定回撤曲线），它会让 `grade()` 拒绝给总分。
    """
    out: Dict[str, Any] = {"score": score, "max": MAX_PER_DIM, "basis": basis,
                           "inputs": dict(inputs), "flag": flag}
    if raw is not None:
        out["raw"] = round(float(raw), 2)
    if provisional is not None:
        out["provisional"] = bool(provisional)
    if score is None:
        # 缺数据：basis 统一以 `insufficient:` 开头，便于机器/人一眼分辨
        # 「没测」（None）与「测了但很差」（0）。
        out["reason"] = reason or "数据不足"
        if not out["basis"].startswith("insufficient:"):
            out["basis"] = "insufficient: " + out["basis"]
    return out


# ══════════════════════════════════════════════════════════════
# 维度 1：样本量
# ══════════════════════════════════════════════════════════════
def _dim_sample_size(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """按**扣费后**成交笔数分段。底部抬高：<30 → None（不是 0）。"""
    trades = _as_float(_first(
        _dig(snapshot, "validation", "costed", "n_trades"),
        _dig(snapshot, "validation", "costed", "nTrades"),
        _dig(snapshot, "liquidityStress", "costed", "nTrades")))
    if trades is None:
        return _dim(None, "产物里读不到扣费后成交笔数（validation.costed.n_trades）",
                    {"n_trades": None}, "缺 n_trades，无法判断样本量", flag="缺数据")
    n = int(trades)
    if n < SAMPLE_MIN:
        return _dim(
            None,
            "成交 %d 笔 < %d：本系统在 n<%d 时统计量本身返回 null，"
            "「样本不足」不等于「样本质量差」，故记 None 而不是 0 分" % (n, SAMPLE_MIN,
                                                                   SAMPLE_MIN),
            {"n_trades": n, "threshold": SAMPLE_MIN},
            "样本不足 n=%d（< %d）" % (n, SAMPLE_MIN))
    score = _lower_band_score(n, SAMPLE_BANDS)
    return _dim(
        score,
        "扣费后成交 %d 笔：≥250 → 20、100~249 → 15、50~99 → 10、30~49 → 5" % n,
        {"n_trades": n},
        raw=float(score))


# ══════════════════════════════════════════════════════════════
# 维度 2：每笔期望（必须扣费后）
# ══════════════════════════════════════════════════════════════
def _dim_expectancy(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """每笔净收益分段：≤0 → 0；0~0.5% → 0~10（**从 0 起算**）；0.5~1.5% → 10~18；
    ≥1.5% → 20。

    ⚠️ (0, 0.5] 段是**从 0 分线性起算**的（每 0.05 个百分点 1 分），不是从 5 分起。
    上一版写的是「0 → 0 分、0.001%/笔 → 5 分」，在 0 处有个 5 分的跳变 —— 一手
    刚过盈亏平衡就白得 5 分，这不合理：**薄利策略的期望值本来就是连续地趋近于
    0 的**，评分不该在那里断层。修掉之后 0.5% 以上段落一字未改。

    **必须用扣费后（net）的 meanNet，不许用 gross。** 原因：gross 每笔期望是
    「假设零成本、随时能按收盘价成交」的纸面数字，而我们的资金成本和冲击成本
    是实打实的（`oneWayBps` 约 31bp/边，往返已 ~62bp）。用 gross 打分等于
    奖励「成本高到根本无法实现的策略」——越是换手快、越是小盘股的策略 gross 越高，
    恰好是扣费后最先死掉的那一批。参照实现也没用 gross，这条与它一致。
    """
    mean_net = _as_float(_first(
        _dig(snapshot, "validation", "costed", "meanNet"),
        _dig(snapshot, "liquidityStress", "base", "meanNet")))
    if mean_net is None:
        return _dim(None, "产物里读不到扣费后每笔净收益（validation.costed.meanNet）",
                    {"meanNet": None}, "缺 meanNet，无法判断每笔期望", flag="缺数据")

    # 产物里的 meanNet 是**分数**（0.0101 = 1.01%/笔），分段表用的是百分数
    pct = mean_net * 100.0
    if pct <= 0:
        score, raw = 0, 0.0
        basis = ("扣费后每笔净收益 %+.3f%%/笔 ≤ 0：扣掉成本后不赚钱，"
                 "再多其他优点也不该上线" % pct)
    elif pct <= 0.5:
        raw = _clamp(_linear(pct, 0.0, 0.5, 0.0, 10.0), 0.0, 10.0)
        score = _round_half_up(raw)
        basis = ("扣费后每笔净收益 %+.3f%%/笔，落在 (0, 0.5] 段："
                 "0~10 分按比例插值，**从 0 分起算**（成本一翻倍就归零的薄利）" % pct)
    elif pct < 1.5:
        raw = 10.0 + (pct - 0.5) / 1.0 * 8.0
        score = _round_half_up(raw)
        basis = ("扣费后每笔净收益 %+.3f%%/笔，落在 (0.5, 1.5) 段："
                 "10~18 分按比例插值（能扛住成本翻倍仍有剩余）" % pct)
    else:
        score, raw = 20, 20.0
        basis = ("扣费后每笔净收益 %+.3f%%/笔 ≥ 1.5%%：扣费后仍有厚边际" % pct)

    t_nw = _as_float(_dig(snapshot, "validation", "costed", "tNw"))
    inputs: Dict[str, Any] = {"meanNet": mean_net, "meanNetPct": round(pct, 4)}
    if t_nw is not None:
        # 只作背景信息，不参与打分：t 值已经体现在「有没有过证据门槛」上，
        # 这里再用一次会重复计权。
        inputs["tNw"] = round(t_nw, 3)
    return _dim(score, basis + "（口径：每笔 net，不是组合年化的 netTop10Annual；"
                             "产物里 meanNet 是小数，乘 100 才是百分点）",
                inputs, raw=raw)


# ══════════════════════════════════════════════════════════════
# 维度 3：风控（当前必然是 None）
# ══════════════════════════════════════════════════════════════
NO_RISK_DATA_REASON = (
    "产物里没有最大回撤，也没有胜率/盈亏比：`factor_rolling.json` 的逐期只存了 IC，"
    "而 IC 波动不是账户回撤（IC 是排序相关性，回撤是净值曲线，两者没有可换算关系）。"
    "**不从 IC 序列反推净值**：那会引入虚假精确 —— 数字看着确定，实际是无中生有。")


def _equity_evidence(rc: Any, mdd: float) -> Tuple[bool, str, Dict[str, Any]]:
    """校验「回撤真的来自净值曲线」的**伴随证据**（QA 口子 1）。

    `source` 只是一个字符串：光填 `source="equity_curve"` 就能解锁总分，等于没锁。
    所以要求同时给出 `equityCurveMeta {nPeriods, startDate, endDate, cumReturn,
    method}`，并做三处自洽检查：

    1. 点数下限（< 60 点的最大回撤没有统计意义）；
    2. 起止日期可解析且 end > start；
    3. 点数密度（每月至少 1 点 —— 拦住「2 个点覆盖 10 年」这种明显编的元数据）。

    若还给了 `equityCurve` 净值序列（≥60 个正数），就**自己重算 MDD** 与传入值
    比对（容差 0.5pp）——这是最强的一档：算得对才算数。

    Returns:
        (是否可信, 人话理由, 明细)
    """
    meta = _first(_dig(rc, "equityCurveMeta"), _dig(rc, "curveMeta"))
    detail: Dict[str, Any] = {"equityCurveMeta": None}
    if not isinstance(meta, dict) or not meta:
        return (False,
                "缺少伴随证据 equityCurveMeta（需要 %s）—— 只有一个 source 字符串"
                "不足以证明回撤来自真实净值曲线" % "/".join(EQUITY_META_REQUIRED),
                detail)
    detail["equityCurveMeta"] = {k: meta.get(k) for k in EQUITY_META_REQUIRED}
    missing = [k for k in EQUITY_META_REQUIRED
               if _first(meta.get(k)) is None and not isinstance(meta.get(k), (int, float))]
    if missing:
        return (False, "equityCurveMeta 不完整（缺 %s）" % "、".join(missing), detail)

    n = _as_float(meta.get("nPeriods"))
    if n is None or n < EQUITY_MIN_PERIODS:
        return (False, "净值点数 %s < %d，太短不足以算最大回撤"
                % (n, EQUITY_MIN_PERIODS), detail)
    start = _parse_date(meta.get("startDate"))
    end = _parse_date(meta.get("endDate"))
    if start is None or end is None or end <= start:
        return (False, "equityCurveMeta 起止日期不合法（%r ~ %r）"
                % (meta.get("startDate"), meta.get("endDate")), detail)
    span_days = (end - start).days
    detail["spanDays"] = span_days
    months = max(span_days / 30.44, 1.0)
    if n < months * EQUITY_MIN_POINTS_PER_MONTH:
        return (False, "点数密度不自洽：%d 个点覆盖 %d 天（每月不足 1 点）"
                % (int(n), span_days), detail)
    if _as_float(meta.get("cumReturn")) is None:
        return (False, "cumReturn 不是数字（%r）" % (meta.get("cumReturn"),), detail)

    curve = _first(_dig(rc, "equityCurve"), _dig(rc, "curve"))
    if isinstance(curve, list) and len(curve) >= EQUITY_MIN_PERIODS:
        vals = [_as_float(v) for v in curve]
        if any(v is None or v <= 0 for v in vals):
            return (False, "equityCurve 含非正/非数字净值，无法重算", detail)
        peak = vals[0]                       # type: ignore[index]
        calc = 0.0
        for v in vals:                       # type: ignore[union-attr]
            peak = max(peak, v)
            if peak > 0:
                calc = max(calc, (peak - v) / peak * 100.0)
        detail["recomputedMddPct"] = round(calc, 2)
        if abs(calc - mdd) > EQUITY_MDD_TOLERANCE_PCT:
            return (False,
                    "传入 maxDrawdownPct=%.2f%% 与净值序列重算的 %.2f%% 不符"
                    "（容差 %.1fpp）" % (mdd, calc, EQUITY_MDD_TOLERANCE_PCT), detail)
        return (True, "元数据齐备 + 净值序列重算一致（%.2f%%）" % calc, detail)

    detail["curveProvided"] = False
    return (True,
            "元数据齐备（%d 点，%s ~ %s，methods=%r），但**未提供净值序列、无法重算**"
            "—— 这仍是声明式证据" % (int(n), start, end, meta.get("method")),
            detail)


def _dim_risk_control(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """只在**显式**拿到最大回撤时给分；否则一律 None。

    刻意只认 `riskControl.maxDrawdownPct` 这种明确字段，不去扫描任何「看起来像
    回撤」的序列（比如 IC 序列、分组收益序列）。理由见 `NO_RISK_DATA_REASON`。

    ⚠️ 来源必须可信、且**有伴随证据**才允许参与总分（QA P0-3 + 口子 1）：
    `source != "equity_curve"` → provisional；`source == "equity_curve"` 但
    `equityCurveMeta` 缺失/不自洽（或与净值序列重算不符）→ **同样 provisional**。
    否则会出现一个极强的反向激励 ——「为了让总分出现，随手补一个好看的回撤数字
    （外加一个字符串）」，而那 20 分是整张表里权重最大的一块。
    """
    mdd = _as_float(_first(
        _dig(snapshot, "riskControl", "maxDrawdownPct"),
        _dig(snapshot, "riskControl", "maxDrawdown")))
    if mdd is None:
        return _dim(None, NO_RISK_DATA_REASON, {"maxDrawdownPct": None},
                    NO_RISK_DATA_REASON, flag="缺数据")
    mdd = abs(mdd)
    rc = _dig(snapshot, "riskControl")
    source = _first(_dig(snapshot, "riskControl", "source"),
                    _dig(snapshot, "riskControl", "mddSource"))
    declared_trusted = source == MDD_TRUSTED_SOURCE
    ev_ok, ev_why, ev_detail = _equity_evidence(rc, mdd)
    trusted = bool(declared_trusted and ev_ok)

    # ── §8.6 / §8.9-IV 第 9 项：dataFingerprint 过期 → 不得 pass ──
    # 只在产物**提供了**指纹时判；缺失由上游 payload 降级保证（缺指纹 →
    # maxDrawdownPct=None → score=None，走不到这里）。adjustMode != hfq 或
    # adjustSource 与当前库期望不符 → 撤销 trusted，按 provisional、不出总分。
    fp = _dig(snapshot, "riskControl", "dataFingerprint")
    fp_stale_reason: Optional[str] = None
    if isinstance(fp, dict) and fp:
        fp_mode = fp.get("adjustMode")
        fp_src = fp.get("adjustSource")
        stale_bits: List[str] = []
        if fp_mode != EXPECTED_ADJUST_MODE:
            stale_bits.append("adjustMode=%r≠%r" % (fp_mode, EXPECTED_ADJUST_MODE))
        if fp_src != EXPECTED_ADJUST_SOURCE:
            stale_bits.append("adjustSource=%r≠%r" % (fp_src, EXPECTED_ADJUST_SOURCE))
        if stale_bits:
            fp_stale_reason = ("dataFingerprint 口径过期（%s）—— 净值链基于旧数据版本，"
                               "需重算；不得据此给出 pass" % "、".join(stale_bits))
            trusted = False
    ev_detail["dataFingerprintStale"] = fp_stale_reason

    if mdd >= MDD_VETO_PCT:
        # 一票否决：不是「没测」，是「测了，很差」。所以记 0 而不是 None。
        return _dim(
            0,
            "最大回撤 %.1f%% ≥ %.0f%% → **一票否决 0 分**（原版口径：这个量级的"
            "回撤已经不属于「参数没调好」，而属于「策略不可用」）"
            % (mdd, MDD_VETO_PCT),
            {"maxDrawdownPct": mdd, "source": source,
             "vetoed": True, "vetoPct": MDD_VETO_PCT,
             "evidence": ev_detail, "evidenceOk": ev_ok, "evidenceNote": ev_why},
            raw=0.0, flag="回撤一票否决", provisional=None if trusted else True)

    score = _upper_band_score(mdd, MDD_BANDS)
    basis = ("最大回撤 %.1f%%：≤10%% → 20、≤20%% → 16、≤30%% → 12、≤40%% → 6、"
             "≤50%% → 3、≥%.0f%% → 0" % (mdd, MDD_VETO_PCT))
    if fp_stale_reason is not None:
        # 指纹过期优先于其它理由：口径都不对了，谈「证据足不足」没意义。
        basis += ("。⚠️ %s → 按 provisional 处理、**不出总分**" % fp_stale_reason)
        flag = "净值数据版本过期"
    elif trusted:
        basis += "。来源可信：%s，可用于总分" % ev_why
        flag = None
    elif declared_trusted:
        basis += ("。⚠️ source 写了 equity_curve，但**伴随证据不足**：%s → "
                  "按 provisional 处理、**不出总分**（光填一个字符串不能解锁总分）"
                  % ev_why)
        flag = "回撤证据不足"
    else:
        basis += ("。⚠️ 来源未标注为真实净值曲线（source=%r）→ 这条曲线仍是**暂定口径**，"
                  "因此**不出总分**：补一个回撤数字不该能把策略顶成 deploy"
                  % (source,))
        flag = "回撤来源未定稿"
    inputs = {"maxDrawdownPct": mdd, "source": source,
              "evidence": ev_detail, "evidenceOk": ev_ok, "evidenceNote": ev_why,
              "dataFingerprintStale": fp_stale_reason,
              "dataFingerprint": dict(fp) if isinstance(fp, dict) else None}
    return _dim(score, basis, inputs, raw=float(score), flag=flag,
                provisional=not trusted)


# ══════════════════════════════════════════════════════════════
# 维度 4：稳健性 = 面板年限（15）+ 人为自由度（5）
# ══════════════════════════════════════════════════════════════
def _panel_years(snapshot: Dict[str, Any]
                 ) -> Tuple[Optional[float], str, Dict[str, Any]]:
    """估算回测覆盖的**自然年数**，返回 (年限, 来源说明, 明细)。

    优先级（每一步都用「能拿到的最硬的证据」，绝不硬编码一个年限）：
      1. 显式起止日期（`panelStart`/`start` + `dataThrough`/`end`）；
      2. `robustness.details[*].cutoffs` 的首期 ~ `dataThrough`
         （这是**验证窗口**，比面板真实起点晚一个回看窗口，因此**偏保守**）；
      3. 实在拿不到日期 → 用 `n_days / 244` 估算，并在来源里标注「估算」。
    """
    end = _first(_dig(snapshot, "dataThrough"),
                 _dig(snapshot, "validation", "end"),
                 _dig(snapshot, "meta", "end"))
    end_date = _parse_date(end)

    explicit_start = _first(_dig(snapshot, "panelStart"),
                            _dig(snapshot, "dataStart"),
                            _dig(snapshot, "validation", "start"),
                            _dig(snapshot, "meta", "start"))
    start_date = _parse_date(explicit_start)
    if start_date is not None and end_date is not None:
        years = (end_date - start_date).days / 365.25
        return (years, "显式起止日期 %s ~ %s" % (start_date, end_date),
                {"start": str(start_date), "end": str(end_date)})

    # robustness 的逐格明细里有 cutoffs（逐期选股截止日）
    firsts: List[datetime.date] = []
    lasts: List[datetime.date] = []
    details = _dig(snapshot, "robustness", "details")
    if isinstance(details, list):
        for item in details:
            cutoffs = _dig(item, "cutoffs")
            if not isinstance(cutoffs, list) or not cutoffs:
                continue
            head = _parse_date(cutoffs[0])
            tail = _parse_date(cutoffs[-1])
            if head is not None:
                firsts.append(head)
            if tail is not None:
                lasts.append(tail)
    if firsts:
        start = min(firsts)
        stop = max([end_date] + lasts) if end_date is not None else max(lasts)
        years = (stop - start).days / 365.25
        return (years,
                "验证窗口首期 ~ 数据截止（%s ~ %s；起点比面板真实起点晚一个回看窗口，"
                "偏保守）" % (start, stop),
                {"start": str(start), "end": str(stop)})

    n_days = _as_float(_first(_dig(snapshot, "validation", "costed", "n_days"),
                              _dig(snapshot, "validation", "n_days")))
    if n_days:
        years = n_days / TRADING_DAYS_PER_YEAR
        return (years, "估算：%d 个交易日 / %d" % (int(n_days),
                                                  int(TRADING_DAYS_PER_YEAR)),
                {"nDays": int(n_days), "tradingDaysPerYear": int(TRADING_DAYS_PER_YEAR)})
    return (None, "拿不到任何起止日期或交易日数", {})


def _years_score(years: Optional[float]) -> Tuple[Optional[float], str]:
    """<5 年 → 0；5~10 年线性 0→12；≥10 年 → 12。"""
    if years is None:
        return (None, "无年限数据")
    if years < YEARS_MIN:
        return (0.0, "%.2f 年 < %.0f 年 → 0 分（一轮完整牛熊都没覆盖到）"
                % (years, YEARS_MIN))
    if years >= YEARS_FULL:
        return (YEARS_MAX_SCORE, "%.2f 年 ≥ %.0f 年 → 满 %.0f 分"
                % (years, YEARS_FULL, YEARS_MAX_SCORE))
    score = YEARS_MAX_SCORE * (years - YEARS_MIN) / (YEARS_FULL - YEARS_MIN)
    return (score, "%.2f 年，在 %.0f~%.0f 年之间线性插值 → %.2f/%.0f"
            % (years, YEARS_MIN, YEARS_FULL, score, YEARS_MAX_SCORE))


def _positive_ratio_score(ratio: Optional[float]) -> Tuple[Optional[float], str]:
    """网格里「净年化 > 0」的格数占比 → 0~4 分。

    1.0 → 满 4；0.8~1.0 线性 0→4；< 0.8 → 0。
    斜坡起点 0.8 与产物自己的 `robustness.criterion`（positiveRatio < 7/9 → weak）
    同向：9 格里**有 1 格在亏**就已经够不上这个分项了（7/9=0.778 → 0 分）。
    """
    if ratio is None:
        return (None, "无 positiveRatio 数据")
    if ratio < POSITIVE_RATIO_RAMP_START:
        return (0.0, "%.0f%% 的格点为正（< %.0f%%）→ 0 分"
                % (ratio * 100, POSITIVE_RATIO_RAMP_START * 100))
    if ratio >= 1.0:
        return (POSITIVE_RATIO_MAX, "全部格点净年化为正 → 满 %.0f 分" % POSITIVE_RATIO_MAX)
    score = _clamp(_linear(ratio, POSITIVE_RATIO_RAMP_START, 1.0, 0.0, POSITIVE_RATIO_MAX),
                   0.0, POSITIVE_RATIO_MAX)
    return (score, "%.0f%% 的格点为正 → %.2f/%.0f" % (ratio * 100, score, POSITIVE_RATIO_MAX))


def _worst_net_score(worst: Optional[float], median: Optional[float]
                     ) -> Tuple[Optional[float], str]:
    """最差格点净年化 → 0~4 分。

    看最差的那格而不是最好的那格：**稳健性的定义就是「最坏情况下还剩什么」**。
    用「是否 ≥ 中位数的 50%」而不是绝对阈值，是为了让不同量级的策略可比
    （中位数已经隐含了这个策略自身的收益水平）。
    """
    if worst is None:
        return (None, "无最差格点净年化数据")
    if worst <= 0:
        return (0.0, "最差格点净年化 %+.2f%% ≤ 0 → 0 分（存在亏钱的参数簇）"
                % (worst * 100))
    if median is None:
        # 没有中位数就只能判「正/负」，给中间分（2 分），不硬凑满分。
        return (WORST_NET_MAX / 2.0,
                "最差格点净年化 %+.2f%% > 0，但缺中位数无法判「是否塌陷」→ 记一半分"
                % (worst * 100))
    threshold = abs(median) * WORST_NET_RELATIVE_MIN
    if worst >= threshold:
        return (WORST_NET_MAX,
                "最差格点净年化 %+.2f%% ≥ 中位数的 %.0f%%（%.2f%%）→ 满 %.0f 分"
                % (worst * 100, WORST_NET_RELATIVE_MIN * 100, threshold * 100,
                   WORST_NET_MAX))
    return (WORST_NET_MAX / 2.0,
            "最差格点净年化 %+.2f%% 虽 > 0，但低于中位数的 %.0f%%（%.2f%%）→ 记一半分"
            % (worst * 100, WORST_NET_RELATIVE_MIN * 100, threshold * 100))


def _dim_robustness(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """稳健性 = 年限（0~12）+ 9 格为正的比例（0~4）+ 最差格点净年化（0~4）。

    **口径二次重定义**：第一版按「人为设定的旋钮个数」给 5 分，结果我们恒定
    9 个旋钮 → 恒 0 分，这一维上限永远只有 15/20，而且方向是反的（加一个更保守
    的 config 键反而扣分）。数 key 只是「过拟合」的**代理指标**，而且在我们这套
    机制里代理错了（因子权重/方向/选择逐期由数据算出，不是人拍的）。

    现在改为直接用**参数扰动的实际结果**度量 —— 这一维的原意就是「策略对参数
    不敏感」，那当然应该看扰动后哪个格子塌了，而不是看我们配了几个 key。
    旋钮个数降级为说明项（写进 basis、不占分）。

    ⚠️ 循环论证检查：这 9 格是**本系统自己跑的参数簇结果**，不是独立样本。
    用它给稳健性打分**不构成**循环论证的前提是：我们从来没有拿评分反过来调这
    9 格（评分是下游只读消费者，pipeline 里 `step_grade` 跑在 `step_score` 之后，
    不回写任何参数）。basis 里显式标注了网格来源与非独立性，避免读者误以为
    这是外部样本外验证。
    """
    years, source, detail = _panel_years(snapshot)
    y_score, y_basis = _years_score(years)

    # 自由度：只说明，不计分
    dof_names = sorted(DOF_INCLUDED)
    dof_count = len(dof_names)

    rob = _dig(snapshot, "robustness")
    details = _dig(snapshot, "robustness", "details")
    nets: List[float] = []
    if isinstance(details, list):
        for item in details:
            value = _as_float(_dig(item, "netAnnual"))
            if value is not None:
                nets.append(value)

    ratio = _as_float(_first(_dig(snapshot, "robustness", "positiveRatio"),
                             _dig(snapshot, "robustness", "positive_ratio")))
    if ratio is None and nets:
        # 产物没给比例时，用逐格 netAnnual 现算（9 格为正的比例），口径一致
        ratio = sum(1 for v in nets if v > 0) / float(len(nets))
    p_score, p_basis = _positive_ratio_score(ratio)

    worst = _as_float(_first(_dig(snapshot, "robustness", "worstNetAnnual"),
                             _dig(snapshot, "robustness", "netAnnual", "min")))
    if worst is None and nets:
        worst = min(nets)
    median = _as_float(_first(_dig(snapshot, "robustness", "netAnnual", "median"),
                              _dig(snapshot, "robustness", "medianNetAnnual")))
    if median is None and nets:
        med = sorted(nets)
        mid = len(med) // 2
        median = med[mid] if len(med) % 2 else (med[mid - 1] + med[mid]) / 2.0
    w_score, w_basis = _worst_net_score(worst, median)

    # ── 网格规模打折（QA P0-1：退化网格白拿满分）──
    # 只有 1 格的「网格」里 obviously positiveRatio=1.0、worst == median，两段各拿
    # 满分 4 分 —— 可 1 格根本谈不上「对参数不敏感」，那 8 分是白送的。
    # 这条对当前产物（9 格）零影响，是给未来加网格时的防呆。
    grid_size = len(nets)
    grid_factor = 1.0
    grid_cap_note = ""
    if grid_size < GRID_MIN_POINTS:
        p_score = w_score = None
        grid_cap_note = ("网格仅 %d 格（< %d）→ 这两段合计记 None："
                         "点数不足以谈「对参数不敏感」，不给分也不当 0 分"
                         % (grid_size, GRID_MIN_POINTS))
    elif grid_size <= 5:
        grid_factor = 0.25
        grid_cap_note = ("网格仅 %d 格（%d~5）→ 两段合计上限 2 分（打 2.5 折）："
                         "点数太少，任何「全正」都可能是运气"
                         % (grid_size, GRID_MIN_POINTS))
    elif grid_size <= 8:
        grid_factor = 0.5
        grid_cap_note = ("网格 %d 格（6~8）→ 两段合计上限 4 分（打 5 折）："
                         "覆盖面仍不足 9 格" % grid_size)
    if grid_factor != 1.0 and p_score is not None and w_score is not None:
        p_score = p_score * grid_factor
        w_score = w_score * grid_factor

    inputs: Dict[str, Any] = {
        "years": None if years is None else round(years, 3),
        "yearsSource": source,
        "positiveRatio": None if ratio is None else round(ratio, 4),
        "worstNetAnnual": None if worst is None else round(worst, 4),
        "medianNetAnnual": None if median is None else round(median, 4),
        "gridSize": grid_size,
        "gridFactor": grid_factor,
        "gridMinPoints": GRID_MIN_POINTS,
        "gridSource": "本系统 %d 格参数簇（非独立样本；评分不回写参数，故不构成循环论证）"
                      % grid_size,
        "yearsScore": None if y_score is None else round(y_score, 2),
        "positiveRatioScore": None if p_score is None else round(p_score, 2),
        "worstNetScore": None if w_score is None else round(w_score, 2),
        # 自由度只作说明，**故意不叫 dofScore** —— 曾经有个 dofScore 字段占 5 分，
        # 留一个同名字段会让人误以为它还在计分。
        "dofNote": "人为设定旋钮 %d 个，仅作说明不计分" % dof_count,
        "dof": dof_count,
        "dofNames": dof_names,
    }
    inputs.update(detail)
    grid_note = ""
    if isinstance(rob, dict) and rob:
        grid_note = ("；网格来源：本系统自己的 %d 格参数簇，**不是独立样本**（不是样本外、"
                     "也不是外部数据验证）；它只能说明「在我们试过的这几个参数附近没有崩」，"
                     "**不能**说明「对任意参数都稳」；评分不回写参数，故不构成循环论证"
                     % grid_size)
    if grid_cap_note:
        grid_note += "；**gridSize=%d**：%s" % (grid_size, grid_cap_note)

    missing_parts = [name for name, val in
                     (("年限", y_score), ("positiveRatio", p_score),
                      ("最差格点", w_score)) if val is None]
    if missing_parts:
        # 三段缺一段就整维 None：缺数据时只拿剩下的凑分会给出一个「看起来完整」
        # 的假分数，违背本模块的红线。
        if grid_size < GRID_MIN_POINTS:
            basis = ("**网格不足**：gridSize=%d < %d，年限单独也撑不起「稳健」"
                     "（年限来源：%s）。故整维记 None，不拿年限一段凑分，"
                     "也不把「1 格全正」当稳健"
                     % (grid_size, GRID_MIN_POINTS, source))
            return _dim(None, basis, inputs,
                        "网格不足 gridSize=%d（< %d）" % (grid_size, GRID_MIN_POINTS),
                        flag="网格不足")
        basis = ("缺 %s（年限来源：%s），故稳健性整维记 None 而不是用可得部分凑分"
                 % ("、".join(missing_parts), source))
        return _dim(None, basis, inputs,
                    "稳健性三段数据不齐：缺 %s" % "、".join(missing_parts),
                    flag="缺数据")

    raw = y_score + p_score + w_score
    basis = ("gridSize=%d；年限 %s；%s；%s。旋钮个数仅作说明不计分（%d 个：%s）——"
             "数 key 是「过拟合」的代理指标，且在我们这套机制里代理错了"
             "（因子权重/方向/选择逐期由数据决定，不是人拍的）%s"
             "。→ 结论：策略在我们试过的那一小片参数空间里没有崩，"
             "但稳健性**只被证明到这个范围内**，不等于对任意参数稳健。"
             "要真正独立，需要一份**没有参与任何选择**的样本外区间"
             "（例如留最后 12 个月不参与因子选择、只用于验证）；"
             "本维只证明「在已试参数附近未崩」"
             % (grid_size, y_basis, p_basis, w_basis, dof_count,
                "、".join(dof_names), grid_note))
    return _dim(_round_half_up(raw), basis, inputs, raw=raw,
                flag="自建网格，非样本外")


# ══════════════════════════════════════════════════════════════
# 维度 5：执行真实度
# ══════════════════════════════════════════════════════════════
def _dim_exec_realism(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """以「是否做过**分层**冲击成本测试」为准，并叠加 dataSanity 护栏（§8.5）。

    这是对外入口：先算原始的执行真实度，再按 `dataSanity.ok` 叠加数据体检结论。
    拆成 core + 包装是为了不改动原有分层测试的各条分支（它们的单测已全绿），
    护栏只做「加一层锁」，不重写原逻辑。

    dataSanity.ok=false 时（§6.3 / §8.5，cap 而非 veto）：
      * flag 非空（「数据体检未通过」）→ `_apply_verdict_cap()` 据此 cap 到 refine；
      * score 一律压到 < MAX_PER_DIM（即便分层测试通过也不给 pass）；
      * basis 写明真实计数，`inputs.dataSanityCounts` 带机器可读明细。
    """
    dim = _dim_exec_realism_core(snapshot)
    ds = _dig(snapshot, "dataSanity")
    if not isinstance(ds, dict) or ds.get("ok") is not False:
        return dim

    counts = _dig(ds, "counts")
    counts = dict(counts) if isinstance(counts, dict) else {}
    # 只挑文档 §6.3 点名的两个计数进文案（其余留在 inputs 里机器可读）。
    daily_over = counts.get("daily_over_limit")
    near_zero = counts.get("near_zero_05")

    def _cnt(name: str, value: Any) -> str:
        return "%s %s 格" % (name, int(value)) if isinstance(value, (int, float)) else "%s ?" % name

    basis = ("数据体检未通过（dataSanity.ok=false）：单日越限 %s / 近零价 %s，"
             "执行假设所依赖的行情不可信 —— 分层成本测试即便做过，也不能据此给出 pass；"
             "分数照发、只压结论。原执行真实度判定：%s"
             % (_cnt("daily_over_limit", daily_over), _cnt("near_zero_05", near_zero),
                dim.get("basis") or "无"))

    out = dict(dim)
    out["flag"] = DATA_SANITY_FLAG
    # score 压到 < 满分：原来满分 20 的「分层测试通过」也不给 pass。
    score = out.get("score")
    if score is not None and score >= MAX_PER_DIM:
        out["score"] = MAX_PER_DIM - 1
        out["raw"] = float(MAX_PER_DIM - 1)
    ins = dict(out.get("inputs") or {})
    ins["dataSanityCounts"] = counts
    ins["dataSanityOk"] = False
    out["inputs"] = ins
    out["basis"] = basis
    if out.get("reason"):
        # 原来是「缺数据」的 reason 与新 flag 并存会自相矛盾，清掉。
        out["reason"] = "数据体检未通过，执行假设不可信"
    return out


def _dim_exec_realism_core(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """以「是否做过**分层**冲击成本测试」为准（原始判定，不含 dataSanity 叠加）。

    执行真实度问的是「回测里的成交假设有多脏」：能不能买到、滑点多少、冲击成本
    随成交额怎么变。统一费率（每笔固定 bp）是最弱的假设 —— 它默认大盘股和小盘股
    冲击一样，而实际小盘股的冲击成本可能是大盘股的好几倍。做了分层（按成交额档位
    给不同倍率）说明至少直面了这个问题，才有资格拿满分。
    """
    ls = _dig(snapshot, "liquidityStress")
    cs = _dig(snapshot, "costSensitivity")
    tiered = (_dig(snapshot, "liquidityStress", "basis") == "tiered-impact"
              or _dig(snapshot, "costSensitivity", "basis") == "tiered-impact")
    has_sensitivity = isinstance(cs, dict) and bool(cs)
    costed = _dig(snapshot, "validation", "costed")
    has_costed = isinstance(costed, dict) and bool(costed)

    capped = _as_float(_first(_dig(snapshot, "liquidityStress", "nLiquidityCapped"),
                              _dig(snapshot, "costSensitivity", "nLiquidityCapped")))
    dirty = ""
    if capped is not None and capped > 0:
        dirty = ("；另有 %d 笔样本因成交额/流动性污染被降级处理"
                 "（tier 降档），说明执行假设并非全样本可信" % int(capped))

    # 门槛与两个口径的净年化：全部从产物读，代码里不出现任何业务数字。
    # ⚠️ 单位：`net1`/`net2`/`netTop10Annual`/`meanNet` **都是小数**
    # （年化写成 0.5 表示 50%，每笔写成 0.01 表示 1%），要乘 100 才能当百分数看。
    # 单位写错不会报错，只会得到一个「看起来合理」的错答案 —— 所以这里显式存两份：
    # 原始小数 + （必要时）百分数。
    thresholds = _first(_dig(snapshot, "liquidityStress", "thresholds"),
                        _dig(snapshot, "costSensitivity", "thresholds"))
    min_retained = _as_float(_dig(thresholds, "minRetained"))
    min_t = _as_float(_dig(thresholds, "minT"))
    gate_bits: List[str] = []
    if min_retained is not None:
        gate_bits.append("保留率 ≥%.0f%%" % (min_retained * 100))
    if min_t is not None:
        gate_bits.append("t_NW ≥%.1f" % min_t)
    gate_text = ""
    if gate_bits:
        # 引用产物自带的门槛，说明「什么算通过」有明文定义，不是评分人拍脑袋。
        gate_text = "（通过门槛取自产物 thresholds：%s）" % "、".join(gate_bits)

    inputs: Dict[str, Any] = {
        "liquidityStressBasis": _dig(snapshot, "liquidityStress", "basis"),
        "hasCostSensitivity": has_sensitivity,
        "nLiquidityCapped": None if capped is None else int(capped),
    }
    if min_retained is not None:
        inputs["minRetained"] = min_retained
    if min_t is not None:
        inputs["minT"] = min_t
    tiered_net1 = _as_float(_first(_dig(snapshot, "liquidityStress", "net1"),
                                   _dig(snapshot, "costSensitivity", "net1")))
    if tiered_net1 is not None:
        inputs["tieredNet1"] = round(tiered_net1, 4)
    # 统一费率口径的净年化单独留一份：它通常**显著高于**分层口径，
    # 用哪个数当「执行真实度」的证据结论完全不同，必须让人一眼看出差别。
    uniform_net = _as_float(_dig(snapshot, "validation", "costed", "netTop10Annual"))
    if uniform_net is not None:
        inputs["uniformNetAnnual"] = round(uniform_net, 4)
    if tiered_net1 is not None and uniform_net:
        inputs["tieredVsUniformRatio"] = round(tiered_net1 / uniform_net, 4)
    retained = _as_float(_first(_dig(snapshot, "liquidityStress", "retainedEdge"),
                                _dig(snapshot, "costSensitivity", "retainedEdge")))
    if retained is not None:
        inputs["retainedEdge"] = round(retained, 4)
    t_nw2 = _as_float(_first(_dig(snapshot, "liquidityStress", "tNw2"),
                             _dig(snapshot, "costSensitivity", "tNw2")))
    if t_nw2 is not None:
        inputs["tNw2"] = round(t_nw2, 3)

    # ── 缺失项必须**按事实分三态**（QA T14-R2 #1，真 bug）──
    # 上一版不管实际缺什么，head 都无脑写「（retainedEdge / tNw2 缺失：…）」，
    # 于是「指标齐、门槛缺」的场景被写成「指标缺失：保留率 31.9%、t_NW 0.76」——
    # 一句话里**点名了两个并不缺失的字段，又漏掉了真正缺的那个**。
    # 文案与事实不符比没有文案更坏：读者会去补那个本来就有值的字段。
    # 所以这里先把缺失集合算出来、写进 inputs（机器可读），再由它生成文案；
    # 单测断言「basis 点名的字段集合 == inputs.missingFields」，两边不可能再漂移。
    missing_gate = [n for n, v in (("minRetained", min_retained), ("minT", min_t))
                    if v is None]
    missing_metric = [n for n, v in (("retainedEdge", retained), ("tNw2", t_nw2))
                      if v is None]
    inputs["missingGateFields"] = missing_gate
    inputs["missingMetricFields"] = missing_metric
    inputs["missingFields"] = missing_gate + missing_metric

    if tiered and (has_sensitivity or has_costed):
        # 12 分 = 「做了分层冲击测试」这一件事本身。
        # 另外 8 分 = 「分层测试**通过**门槛」。这两件事必须分开给分：
        # 我们的实际产物是「测了，而且没过」（保留率 31.9% < 50%、t 0.76 < 2.0、
        # verdict=weak），上一版却给 20 分满分 —— 那读起来像「执行风险已解决」，
        # 实际是「测了，没过」。为了让结果好看而给分，正是本项目最反对的那件事。
        measurable = (retained is not None and t_nw2 is not None
                      and min_retained is not None and min_t is not None)
        passed = bool(measurable and retained >= min_retained and t_nw2 >= min_t)
        detail_text = ("保留率 %s、t_NW %s"
                       % ("%.1f%%" % (retained * 100) if retained is not None else "?",
                          "%.2f" % t_nw2 if t_nw2 is not None else "?"))
        if passed:
            return _dim(
                20,
                "做了分层冲击成本测试（tiered-impact）**且通过门槛**：%s"
                "（门槛 保留率 ≥%.0f%%、t_NW ≥%.1f，取自产物 thresholds）"
                "→ 12（做了）+ 8（过了）= 20。→ 结论：执行假设在全样本上站得住"
                "（但污染样本仍按最差档处理，见末尾注记）"
                % (detail_text, min_retained * 100, min_t)
                + gate_text + dirty,
                inputs, raw=20.0)
        if measurable:
            why = ("；未通过的项：" + "、".join(
                [n for n, bad in (("保留率 %.1f%% < %.0f%%" % (retained * 100,
                                                              min_retained * 100),
                                   retained < min_retained),
                                  ("t_NW %.2f < %.1f" % (t_nw2, min_t),
                                   t_nw2 < min_t)) if bad]) or "无")
            head = ("分层冲击成本测试（tiered-impact）**没通过门槛**：%s%s → "
                    "只给「做了测试」的 12 分，另 8 分（通过门槛）不给。"
                    % (detail_text, why))
            tail = ("。→ 结论：成本冲击下的稳健性**未获证实** —— 这份名单不可直接用于实盘，"
                    "先用「保留率过半 + 翻倍成本后仍显著」的标准重新验一遍")
            flag = "门槛未过"
        else:
            # QA P1-1：缺指标时不能说「没通过门槛」（那是没判定过），
            # 也不能同时说「无法判定」——上一版两句话并存，自相矛盾。
            # QA T14-R2 #1：缺的是**门槛**还是**指标**，文案必须跟着事实走。
            metric_text = ("保留率 %s、t_NW %s"
                           % ("%.1f%%" % (retained * 100) if retained is not None
                              else "未提供",
                              "%.2f" % t_nw2 if t_nw2 is not None else "未提供"))
            if missing_gate and not missing_metric:
                # 指标都在、门槛不在：**不许**说指标缺失（上一版的 bug 就在这）。
                head = ("分层冲击成本测试（tiered-impact）已做，但**门槛缺失**"
                        "（产物未提供 %s），无法判定是否通过门槛；指标为%s，"
                        "保守按未通过记 12 分。"
                        % ("、".join(missing_gate), metric_text))
                flag = "门槛缺失"
            elif missing_metric and not missing_gate:
                head = ("分层冲击成本测试（tiered-impact）已做，但**指标缺失**"
                        "（%s 未提供），无法判定是否通过门槛；门槛为 保留率 ≥%.0f%%、"
                        "t_NW ≥%.1f，保守按未通过记 12 分。"
                        % ("、".join(missing_metric), min_retained * 100, min_t))
                flag = "指标缺失"
            else:
                head = ("分层冲击成本测试（tiered-impact）已做，但**门槛与指标均缺失**"
                        "（门槛缺 %s；指标缺 %s），无法判定是否通过门槛，"
                        "保守按未通过记 12 分。"
                        % ("、".join(missing_gate), "、".join(missing_metric)))
                flag = "门槛与指标均缺失"
            tail = ("。→ 结论：执行质量**未获证实**（不是「已证实不合格」，是「测了但判不了」），"
                    "这份名单不可直接用于实盘")
        return _dim(
            12,
            head + "注意：分层口径的净年化 %s 与统一费率口径 %s 不是同一个数，"
            "**不要拿统一费率那个当分层证据**"
            % ("%.2f%%" % (tiered_net1 * 100) if tiered_net1 is not None else "未提供",
               "%.2f%%" % (uniform_net * 100) if uniform_net is not None else "未提供")
            + gate_text + dirty + tail,
            inputs, raw=12.0, flag=flag)
    if has_costed or has_sensitivity:
        return _dim(
            6,
            "只测了统一费率，未测分层冲击：扣费口径是「每笔固定 bp」，"
            "默认了大盘股与小盘股冲击相同 —— 这在小市值上不成立，"
            "所以比「做了分层但没过」的 12 分更低" + gate_text + dirty
            + "。→ 结论：连「执行假设有多脏」都还没量化，"
              "这里的收益数字只能当**上限**看，不可用于实盘",
            inputs, raw=6.0, flag="仅统一费率")
    return _dim(None, "既没有扣费口径也没有成本敏感性测试（不是「测了很差」，是「没测」）"
                "。→ 结论：执行质量**无证据**，既不能说好也不能说坏；"
                "把它当 0 分（读成「执行很糟」）或当满分（读成「没问题」）都是错的",
                inputs, "缺 liquidityStress / costSensitivity", flag="缺数据")


# ══════════════════════════════════════════════════════════════
# 总分
# ══════════════════════════════════════════════════════════════
def _verdict(total: Optional[int]) -> Optional[str]:
    """≥70 deploy、≥40 refine、<40 abandon（100 分制）。

    ⚠️ **`None` 与 `abandon` 是两件不同的事，不能互换**：
      * `verdict=None` 只用于「**证据不足，无法判断**」（关键维度缺失 / 用了未定稿
        口径 / 一票否决以外的算不出）；读者该做的动作是「去补数据」。
      * 硬否决（回撤 ≥ 一票否决线）走 `verdict="abandon"` + `total=None`：
        结论是「**明确不行**」，不给数字是为了防止 56 分被读成「还差一点」。
    把这两种情况都写成 None，会让「测了、很差」和「没测」看起来一样 —— 而那正是
    这个模块从头到尾在反对的混用。
    """
    if total is None:
        return None
    if total >= DEPLOY_MIN:
        return "deploy"
    if total >= REFINE_MIN:
        return "refine"
    return "abandon"


def _exec_cap_reason(dim: Dict[str, Any]) -> str:
    """把「execRealism 为什么不足以支撑 deploy」压成一句**带真实数字**的话。

    数字全部取自该维的 `inputs`（也就是从产物读进来的那些），不硬编码 ——
    否则快照一更新，理由里就会留着一个过期数字，比没有理由更误导。
    """
    ins = dim.get("inputs") or {}
    flag = dim.get("flag") or "未达满分"
    bits: List[str] = []
    retained = ins.get("retainedEdge")
    min_ret = ins.get("minRetained")
    t_nw2 = ins.get("tNw2")
    min_t = ins.get("minT")
    if retained is not None and min_ret is not None and retained < min_ret:
        bits.append("保留率 %.1f%% < %.0f%%" % (retained * 100, min_ret * 100))
    if t_nw2 is not None and min_t is not None and t_nw2 < min_t:
        bits.append("t_NW %.2f < %.1f" % (t_nw2, min_t))
    if not bits:
        missing = ins.get("missingFields") or []
        if missing:
            bits.append("缺 %s，判不了是否通过" % "/".join(missing))
    detail = "（%s）" % "，".join(bits) if bits else ""
    return "execRealism %s%s，成本冲击下的稳健性未获证实" % (flag, detail)


def _robustness_cap_reason(dim: Dict[str, Any]) -> str:
    """robustness 低于 `ROBUSTNESS_CAP_MIN` 时的理由（同样只用真实字段）。"""
    ins = dim.get("inputs") or {}
    flag = dim.get("flag")
    grid = ins.get("gridSize")
    extra = "，".join([x for x in (flag or "", "gridSize=%s" % grid
                                  if grid is not None else "") if x])
    return ("robustness %s/%d%s < %d，样本外稳健性未获证实（网格是自己试过的参数簇，"
            "不等于对任意参数都稳）"
            % (dim.get("score"), MAX_PER_DIM, ("（%s）" % extra) if extra else "",
               ROBUSTNESS_CAP_MIN))


def _apply_verdict_cap(verdict: Optional[str],
                       dims: Dict[str, Dict[str, Any]],
                       snapshot: Optional[Dict[str, Any]] = None
                       ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """结论上限（cap）：分数够 deploy，但**已知证据说不行**时必须压住。

    为什么必须有这一层（QA 口子 2）：我们的真实结论是「分层冲击成本下检验未通过，
    这份名单不可用」。可只要补一个 10% 的回撤数字，同一份产物就能凑到 76 分 →
    `verdict="deploy"`，而同一份 JSON 里 `execRealism` 的 basis 还写着「不可直接
    用于实盘」。**顶层 verdict 是唯一会被记住的词**，它会拿去推翻已经做出的判断。

    注意 cap **不是否决**：
      * 分数照算、分项照给 —— 人能看到「按分数本该 deploy，但被成本证据压住了」；
      * 只有硬否决（回撤一票否决）才出 `verdict=abandon` + `total=None`。

    Args:
        verdict: 按总分算出的结论（None 表示证据不足，直接原样返回）。
        dims: 五个维度的结果。
        snapshot: 原始快照（可选）。用于 §8.5 的**兜底**：当 `_dim_exec_realism()`
            因其它字段缺失返回 `score=None, flag=None` 时，flag 通道看不见
            dataSanity.ok=false，这里直读快照补上。不传则退回仅 flag 通道
            （保持旧调用兼容）。

    Returns:
        `(最终结论, verdictCapped 或 None)`；`verdictCapped` 只在**真的压住了**时非 None。
    """
    if verdict is None:
        return None, None

    reasons: List[str] = []
    ex = dims.get("execRealism") or {}
    # 「没过的证据」有多种形态：门槛未过 / 门槛或指标缺失判不了 / 只测了统一费率 /
    # 干脆没测。它们的共同点是**flag 非空**（flag 只在「这一维有问题」时才写），
    # 所以统一用 flag 判断，而不是逐个枚举字符串 —— 以后新增一档不会被漏掉。
    #
    # ⚠️ `score < MAX_PER_DIM` 这一半是**防御式条件，当前恒真**：
    # execRealism 现有的 6 个 flag 分支（门槛未过 12 / 门槛缺失 12 / 指标缺失 12 /
    # 门槛与指标均缺失 12 / 仅统一费率 6 / 缺数据 None）没有一个够 20 分，
    # 所以删掉它代码行为一字不变 —— 正因为如此**不能删**：
    # 将来若有人加了「带 flag 但给满分」的分支（语义上自相矛盾：既标了问题又满分），
    # 少了这一半判断，cap 就会在那档上悄悄失效，而且谁都不会发现。
    # 与之配套的语义一致性断言见 tests/test_backtest_grade.py::case_exec_flag_semantics
    # （凡 flag 非空 ⇒ score < max）。
    if ex.get("flag") and (ex.get("score") is None or ex.get("score") < MAX_PER_DIM):
        reasons.append(_exec_cap_reason(ex))

    # ── §8.5 兜底：直读 snapshot.dataSanity.ok ──
    # 若 execRealism 因其它字段缺失返回 score=None/flag=None，上面的 flag 通道
    # 就看不见 dataSanity.ok=false。这里直读快照补一条**同一上限**（CAP_MAX_REFINE）
    # 的 cap 理由 —— 是兜底，不是第二套 veto，不会出现「一个 cap 一个 veto」分叉。
    # 去重：若 execRealism 的 flag 已经是「数据体检未通过」，说明外层已处理，不重复。
    if isinstance(snapshot, dict):
        ds = _dig(snapshot, "dataSanity")
        ds_bad = isinstance(ds, dict) and ds.get("ok") is False
        already = ex.get("flag") == DATA_SANITY_FLAG
        if ds_bad and not already:
            counts = _dig(ds, "counts")
            counts = dict(counts) if isinstance(counts, dict) else {}
            daily_over = counts.get("daily_over_limit")
            near_zero = counts.get("near_zero_05")
            bits: List[str] = []
            if isinstance(daily_over, (int, float)):
                bits.append("单日越限 %d 格" % int(daily_over))
            if isinstance(near_zero, (int, float)):
                bits.append("近零价 %d 格" % int(near_zero))
            detail = "（%s）" % "、".join(bits) if bits else ""
            reasons.append(
                "数据体检未通过 dataSanity.ok=false%s，执行假设所依赖的行情不可信"
                "（兜底：execRealism 维度未捕获到该信号）" % detail)

    rb = dims.get("robustness") or {}
    rb_score = rb.get("score")
    if rb_score is not None and rb_score < ROBUSTNESS_CAP_MIN:
        reasons.append(_robustness_cap_reason(rb))

    if not reasons:
        return verdict, None
    if VERDICT_ORDER[verdict] <= VERDICT_ORDER[CAP_MAX_REFINE]:
        # 本来就已经在 cap 线以下（refine / abandon），压不动也不需要压；
        # 但绝不因此改写成 deploy —— 这里只做「降级」，从不升级。
        return verdict, None
    return CAP_MAX_REFINE, {
        "from": verdict,
        "to": CAP_MAX_REFINE,
        "reason": "；".join(reasons),
    }


def grade(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """对一份 `factor_score.json` 快照做 5 维 100 分制评分。

    Args:
        snapshot: `data/factor_score.json` 的完整 dict（也接受只含相关字段的子集）。

    Returns:
        `{"schemaVersion", "dimensions", "total", "maxPossible", "verdict",
           "verdictCapped", "missing", "criticalMissing", "rawSum", "rawSumRatio",
           "normalized", "provisional", "antiMisread", "note"}`，partial 时另有
        `"partial": True` 与 `"normalizedFrom"`。

        `total` 为 None 表示**不给结论**（关键维度缺失 / 用到了未定稿口径），
        不是「得了 0 分」。

        ⚠️ **`verdict=None` 与 `verdict="abandon"` 的边界**（必须分开）：
          * `verdict=None` 只用于「**证据不足，无法判断**」——关键维度缺失、
            用了未定稿口径、或根本没有任何可得维度。动作是「去补数据」。
          * `verdict="abandon"` + `total=None` 用于**硬否决**（回撤 ≥ 一票否决线）。
            结论是「明确不行」，不给数字是为了防止「56 分」被读成「还差一点」。
        ⚠️ `verdictCapped`：cap 生效时是 `{"from","to","reason"}`，
        否则为 None。它说明「按分数本该 deploy，但被某条已知证据压住了」。

        ⚠️ **`rawSum` 是陷阱字段，不是分数**（QA P0-2）：当前产物
        `rawSum=56 / maxPossible=80`，`56/80` 恰好 `= 70.0%`，而 `DEPLOY_MIN=70` —
        **任何人把分项一加一除，就会读成「达 deploy 线」**。所以：
          * `rawSum`/`rawSumRatio` 都带 `normalized: false` 与 `antiMisread` 说明；
          * `total` 在关键维度缺失或 provisional 时**必须**为 None。

    Raises:
        不抛异常：任何字段缺失都落到 `score=None` + `reason`，由调用方决定怎么展示。
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    dims: Dict[str, Dict[str, Any]] = {
        "sampleSize": _dim_sample_size(snap),
        "expectancy": _dim_expectancy(snap),
        "riskControl": _dim_risk_control(snap),
        "robustness": _dim_robustness(snap),
        "execRealism": _dim_exec_realism(snap),
    }

    missing = [name for name in DIMENSIONS if dims[name]["score"] is None]
    critical_missing = [n for n in missing if n in CRITICAL_DIMENSIONS]
    scored = [n for n in DIMENSIONS if dims[n]["score"] is not None]
    max_possible = MAX_PER_DIM * len(scored)
    raw_sum = sum(int(dims[n]["score"]) for n in scored)
    # 用到了未定稿口径的维度（当前只有「回撤来源不是真实净值曲线」这一种）
    provisional_dims = [n for n in DIMENSIONS if dims[n].get("provisional")]
    # 硬否决（QA P0-3 的悬崖）：回撤 ≥MDD_VETO_PCT 时，该维度 0 分还不够 ——
    # 0 分只让总分少 20，55% 回撤照样能凑出 56 分（refine）。一票否决必须是
    # **结论级**的，不能只是「扣完 20 分」。
    vetoes = ["%s: 最大回撤 %.1f%% ≥ %.0f%%"
              % (n, (dims[n].get("inputs") or {}).get("maxDrawdownPct") or 0.0,
                 MDD_VETO_PCT)
              for n in DIMENSIONS if (dims[n].get("inputs") or {}).get("vetoed")]
    ratio = round(raw_sum / max_possible, 4) if max_possible else None

    out: Dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "dimensions": dims,
        "total": None,
        "maxPossible": max_possible,
        "verdict": None,
        "missing": missing,
        "criticalMissing": critical_missing,
        # ── 陷阱字段（只供诊断，禁止当分数用）──
        "rawSum": raw_sum,
        "rawSumRatio": ratio,
        "normalized": False,
        "provisional": bool(provisional_dims),
        "provisionalDimensions": provisional_dims,
        "vetoes": vetoes,
        "antiMisread": None,
        # cap 生效时才有值：{"from","to","reason"}。字段常驻（哪怕是 None），
        # 页面/日志不必做缺键判断。
        "verdictCapped": None,
    }

    def _set_anti_misread(why: str) -> None:
        """写死一句「禁止自行相加」，把 70% 的算术巧合讲明白。

        没有任何可得维度时（`maxPossible == 0`，例如 `grade({})`）**不写比例**：
        上一版会拼出「等于 maxPossible 的 ?；? 只是算术巧合」，两个 `?` 占位符
        既不是数字也不算说明，只让人以为程序崩了。这种情况直接说「证据不足」。
        """
        if not max_possible:
            out["antiMisread"] = (
                "禁止自行相加：证据不足（没有任何可得维度：maxPossible=0，rawSum=%d），"
                "不计算比例，也不构成任何判定 —— 需要的是补数据，"
                "而不是把 0 当成 0 分。" % raw_sum)
            return
        pct = "%.1f%%" % (ratio * 100) if ratio is not None else "?"
        out["antiMisread"] = (
            "禁止自行相加：rawSum=%d 虽等于 maxPossible 的 %s，但%s total 必须为 None；"
            "%s 只是算术巧合，不构成 deploy 判定"
            % (raw_sum, pct, why, pct))

    if vetoes:
        # 硬否决优先于一切：回撤一票否决时不给总分，但结论直接是 abandon。
        # 「total=None + verdict=abandon」是刻意的：给个数字会让人以为「还能救」。
        out["verdict"] = "abandon"
        out["note"] = ("一票否决（%s）：最大回撤达到 %.0f%% 就不属于「参数没调好」，"
                       "而属于「策略不可用」。故**不出总分**、结论直接 abandon —— "
                       "任何分数都不该把这种回撤洗成「可以上线」。"
                       % ("；".join(vetoes), MDD_VETO_PCT))
        _set_anti_misread("触发一票否决（%s）时" % "；".join(vetoes))
        return out

    if critical_missing:
        # 铁律一：关键维度缺失 → 只给分项，不给总分与结论。
        # 缺风控还给「可上线」结论是危险的（见 CRITICAL_DIMENSIONS 的注释）。
        out["note"] = ("关键维度缺失（%s），按铁律不给总分与结论 —— "
                       "缺 %s 时任何「可上线」判断都是不负责任的。分项照给，便于逐项改进。"
                       % ("、".join(critical_missing), "、".join(critical_missing)))
        _set_anti_misread("缺 %s 时" % "、".join(critical_missing))
        return out

    if provisional_dims:
        # 铁律三（QA P0-3）：用未定稿口径算出的总分，比没有总分更危险 ——
        # 它会让「补一个好看的回撤数字」变成一条直通 deploy 的捷径。
        out["note"] = ("维度 %s 用到了**未定稿口径**（provisional），按铁律不给总分与结论："
                       "拿未定稿曲线算出来的总分**比没有总分更危险**（更容易误导），"
                       "让它出现在总分里，等于奖励「为了让分数好看而填一个数」。"
                       % "、".join(provisional_dims))
        _set_anti_misread("%s 用未定稿口径时" % "、".join(provisional_dims))
        return out

    if missing:
        # 铁律二：非关键维度缺失 → 按可得维度归一化到 100 分制，但必须标 partial，
        # 否则「4 维满分 = 100 分」会被误读成「五维齐备且满分」。
        total = _round_half_up(raw_sum / max_possible * 100.0)
        out["total"] = total
        out["partial"] = True
        out["normalized"] = True
        out["normalizedFrom"] = "%d/5 维" % len(scored)
        out["note"] = ("非关键维度缺失（%s），总分按 %d/5 维归一化到 100 分制"
                       "（原币 %d/%d 分）；结论偏乐观，请结合缺失项一起看。"
                       % ("、".join(missing), len(scored), raw_sum, max_possible))
    else:
        total = int(raw_sum)
        out["total"] = total
        out["note"] = "五维齐备（%d/%d 分）。" % (total, max_possible)

    # ── 结论：先按分数算，再由「已知证据」压上限（cap）──
    # 这一步不能省：76 分 + 「成本冲击下检验未通过」同时出现时，读者只会记住
    # verdict 那个词（QA 口子 2）。cap 只降不升，且不否决（分数照给）。
    capped, cap_info = _apply_verdict_cap(_verdict(out["total"]), dims, snap)
    out["verdict"] = capped
    out["verdictCapped"] = cap_info
    if cap_info:
        out["note"] = (out["note"] + " ⚠️ 结论已从 %s 压到 %s：%s"
                       % (cap_info["from"], cap_info["to"], cap_info["reason"]))
    return out


def summarize(result: Dict[str, Any]) -> str:
    """把 `grade()` 的结果压成一行日志（pipeline 打印用；不含任何业务判断）。

    看日志的人也会**心算**（QA P0-2），所以 `antiMisread` 必须出现在这一行里，
    不能只把 `total=None` 打出来就说完了。flag（人读短标）也一并带上，
    让「12/20」变成「12/20·门槛未过」。
    """
    dims = result.get("dimensions") or {}
    parts = []
    for name in DIMENSIONS:
        dim = dims.get(name) or {}
        score = dim.get("score")
        cell = "%s=%s" % (name, "?" if score is None else score)
        flag = dim.get("flag")
        if flag:
            cell += "(%s)" % flag
        parts.append(cell)
    total = result.get("total")
    verdict = result.get("verdict") or "-"
    head = "总分 %s / %s（%s）" % ("None" if total is None else total,
                                result.get("maxPossible"), verdict)
    if result.get("partial"):
        head += " partial(%s)" % result.get("normalizedFrom")
    if result.get("provisional"):
        head += " provisional(%s)" % "、".join(result.get("provisionalDimensions") or [])
    cap = result.get("verdictCapped")
    if isinstance(cap, dict):
        # 「deploy 被压到 refine」必须和 verdict 出现在同一行：只打 refine
        # 会让人以为是分数不够，实际是分数够、被证据压住了。
        head += " capped(%s→%s)" % (cap.get("from"), cap.get("to"))
    line = "%s｜%s" % (head, " ".join(parts))
    if isinstance(cap, dict):
        line += "｜⛔ %s" % cap.get("reason")
    if result.get("antiMisread"):
        line += "｜⚠ %s" % result["antiMisread"]
    return line
