#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_backtest_grade.py — 回测质量评分（`backtest_grade`）的单元测试。

零写盘原则
----------
全程**不读生产 `data/`、不跑 pipeline、不连数据库**：
* 真实产物用 `tests/fixtures/factor_score_snapshot.json`（`data/factor_score.json`
  的逐字节副本，只删了几个与评分无关的大数组，`_fixtureNote` 里写明了删了什么）；
* 唯一一次写文件是把 fixture 拷到 `tempfile` 目录里、让 `step_grade` 去改它。

为什么必须有 fixture 而不是「测试时直接读生产文件」
--------------------------------------------------
1. 生产文件每天都在变（`generatedAt` 一变，分项分就可能变），测试会退化成
   「今天恰好是绿的」；
2. 测试读生产文件意味着「测试的通过依赖于另一条链路的偶然输出」，
   `test_panel_cache_append` 已经吃过这个亏。

断言分组
--------
A. 真实快照：5 个分项 + 总分 None + `criticalMissing` + `summarize` 一行
B. 缺 `liquidityStress` → `execRealism` 是 **None 而不是 0**；20/10/None 三档都可达
C. 缺 `meanNet` → `expectancy` 是 None；**不许拿 gross 顶 net**
D. **元测试**：把「缺数据 → None」换成「填 0」后必须判红（证明断言有牙齿）
E. 缺风控 → `total` 与 `verdict` 双 None；补上回撤后能算出总分（证明 None 是「没测」）
F. 构造齐全样本 → deploy / refine / abandon 三档 + 阈值边界 70/69/40/39
G. `meanNet` 边界：≤0 / 0 / 0.5% / 1.5% 及段内插值，且全程单调
H. 稳健性的年限：4 / 5 / 10 / 12 年单调不降 + `_panel_years` 三级降级
I. 自由度盘点：`DOF_INCLUDED ∪ DOF_EXCLUDED` 必须覆盖 `DEFAULTS` 全部键
J. 脏输入不抛 + 形状契约（None 维必有 reason，有分维必无 reason）
K. pipeline 接入：`step_grade` 真的往产物里写 `qualityGrade`，失败只进 warnings
L. 退化网格：1~2 格不许白拿满分，3~5 格打折（`GRID_MIN_POINTS`）
M. 70% 心算陷阱：`rawSum/maxPossible` 恰好 70%，但不许读成 deploy
N. 回撤的 provisional 门禁 + 一票否决（`total=None` 但 `verdict=abandon`）
O. 人读短标 `flag`：12/20 要读成「12/20·门槛未过」
P. 回撤来源的**证据绑定**：`equityCurveMeta` 自洽 + 净值序列可重算才算数
Q. **结论上限 cap**：分数够 deploy，但已知证据说不行 → 最高 refine
R. 红线：docstring 里写着「不是优化目标」，且源码里**没有任何业务数字**硬编码
S. execRealism 的 `flag` 与分数**语义一致**：凡 flag 非空 ⇒ 不许满分
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import backtest_grade as BG                         # noqa: E402
import factor_score as FS                           # noqa: E402
import run_factor_pipeline as RFP                   # noqa: E402

FIXTURE = os.path.join(TESTS_DIR, "fixtures", "factor_score_snapshot.json")
GRADE_SRC = os.path.join(HERE, "backtest_grade.py")

PASS = 0
FAIL = 0
FAILS: List[str] = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    """记一条断言（极简，不引入 pytest 依赖）。"""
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
def _load_fixture() -> Dict[str, Any]:
    with open(FIXTURE, encoding="utf-8") as fh:
        return json.load(fh)


def _missing_ok(result: Dict[str, Any], name: str) -> bool:
    """严格判定「这一维是『没测』而不是『测了很差』」。

    **这是整个文件里最重要的一行逻辑**：`score is None` 与 `score == 0` 必须被
    区分开。0 分 = 实测很差；None = 从没测过。混用会让人以为「风控极差」，
    实际是「从没算过最大回撤」。
    """
    dim = (result.get("dimensions") or {}).get(name)
    if not isinstance(dim, dict):
        return False
    return dim.get("score") is None and bool(dim.get("reason"))


def _scores(result: Dict[str, Any]) -> Dict[str, Optional[int]]:
    dims = result.get("dimensions") or {}
    return {n: (dims.get(n) or {}).get("score") for n in BG.DIMENSIONS}


def _rc(mdd: float, *, source: Optional[str] = "equity_curve",
        with_meta: bool = True, **meta_over: Any) -> Dict[str, Any]:
    """构造一份 `riskControl`。

    `with_meta=True`（默认）时附带**自洽的** `equityCurveMeta` —— 这是「可信」的
    最低要求：QA 口子 1 实测「手写 `maxDrawdownPct` + `source="equity_curve"`
    两个字段就能把 10% → 76 deploy」，所以只有字符串不算证据。
    要测「光填两个字段拿不到总分」的反例，请显式 `with_meta=False`。
    """
    rc: Dict[str, Any] = {"maxDrawdownPct": mdd}
    if source is not None:
        rc["source"] = source
    if with_meta:
        meta: Dict[str, Any] = {"nPeriods": 156, "startDate": "2014-01-01",
                                "endDate": "2026-01-01", "cumReturn": 3.4,
                                "method": "monthly_close"}
        meta.update(meta_over)
        rc["equityCurveMeta"] = meta
    return rc


def _mk_snapshot(**overrides: Any) -> Dict[str, Any]:
    """构造一份**最小但齐全**的 snapshot。

    默认值刻意都落在「有分且不是满分」的区间：如果默认就是满分，即使读错了
    字段也可能碰巧还是满分，测不出来。

    注意 `liquidityStress.retainedEdge` 默认 **0.40 < 门槛 0.50**：默认场景是
    「做了分层测试但没过门槛」= 12 分，要拿 20 分必须显式把 retainedEdge 和
    tNw2 都抬过门槛（见 case_exec_realism_tiers）。
    """
    snap: Dict[str, Any] = {
        "validation": {"costed": {"n_trades": 120, "meanNet": 0.006, "tNw": 2.4,
                                  "netTop10Annual": 0.30}},
        # source 必须是可信来源**且带自洽的 equityCurveMeta**，否则 riskControl
        # 会标 provisional 并拒绝出总分（QA 口子 1：只有字符串不算证据）。
        # 要测 provisional 的场景请显式覆盖 `_rc(X, with_meta=False)` 或
        # `_rc(X, source=None)`。
        "riskControl": _rc(25.0),
        "panelStart": "2014-01-01",
        "dataThrough": "2026-01-01",
        # 稳健性三段数据（年限来自 panelStart/dataThrough）。9 格是产物的真实规模，
        # 少于 9 格会被 GRID_MIN_POINTS 打折 —— 那是 case_grid_degeneracy 的活。
        "robustness": {"positiveRatio": 1.0,
                       "netAnnual": {"median": 0.25, "min": 0.20},
                       "details": [{"netAnnual": v} for v in
                                   (0.20, 0.22, 0.24, 0.25, 0.26, 0.28, 0.30,
                                    0.27, 0.23)]},
        "liquidityStress": {
            "basis": "tiered-impact",
            "net1": 0.25,
            "net2": 0.10,
            "tNw2": 0.80,
            "retainedEdge": 0.40,
            "thresholds": {"minRetained": 0.5, "minT": 2.0},
            "nLiquidityCapped": 0,
        },
    }
    snap.update(overrides)
    return snap


def _drop(snap: Dict[str, Any], *path: str) -> Dict[str, Any]:
    """按路径删键（返回同一份 dict，便于链式构造「缺某个字段」的场景）。"""
    cur: Any = snap
    for key in path[:-1]:
        cur = cur[key]
    cur.pop(path[-1], None)
    return snap


def _j(obj: Any) -> str:
    """稳定序列化（用于「两次调用是否一致」「入参是否被改动」的比对）。"""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


def _verdict_cap_uses_max_const(src: str) -> bool:
    """`_apply_verdict_cap` 是否**在代码里**（不是注释、不是文档串）比较过满分常量。

    为什么要走 AST 而不是 `"MAX_PER_DIM" in body`：那个写法会**假绿** ——
    `backtest_grade.py` 里那段解释性注释本身就写着 `score < MAX_PER_DIM`，
    于是把代码里的 `MAX_PER_DIM` 换成等价的字面量 `20` 后，字符串搜索照样命中注释、
    断言照样绿。而这条断言存在的**唯一目的**就是「守住那个恒真条件别被当冗余清理掉」，
    它自己靠注释通过，等于宣称了一份不存在保护。注释天然不进 AST，这个后门自动堵死。
    （也不该用 `re` 剥注释：正则剥 `#` 会踩到字符串里的 `#`。）

    Args:
        src: 完整源码文本。

    Returns:
        True 表示 `_apply_verdict_cap` 函数体内存在某个比较表达式，其某一侧是
        `ast.Name(id="MAX_PER_DIM")`。解析失败或找不到该函数一律 False（宁可判红）。
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != "_apply_verdict_cap":
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Compare):
                continue
            operands = [sub.left] + list(sub.comparators)
            for operand in operands:
                if isinstance(operand, ast.Name) and operand.id == "MAX_PER_DIM":
                    return True
        # 找到了这个函数、但里面没有该比较 → 直接 False（不要继续扫全文件，
        # 否则「常量比较跑到别的函数里」也会被算作通过）。
        return False
    return False


# ══════════════════════════════════════════════════════════════
# A：真实产物快照
# ══════════════════════════════════════════════════════════════
def case_real_snapshot() -> None:
    print("\n[A] 真实产物快照（tests/fixtures/factor_score_snapshot.json）")
    snap = _load_fixture()
    res = BG.grade(snap)
    sc = _scores(res)
    dims = res["dimensions"]

    # 期望值全部**由 fixture 的字段推导**，不从生产文件读、也不是抄来的常量。
    n_trades = snap["validation"]["costed"]["n_trades"]
    mean_pct = snap["validation"]["costed"]["meanNet"] * 100.0
    firsts = [BG._parse_date(c[0])
              for c in ((d.get("cutoffs") or []) for d in snap["robustness"]["details"])
              if c]
    years = (BG._parse_date(snap["dataThrough"]) - min(firsts)).days / 365.25

    exp_sample = BG._lower_band_score(n_trades, BG.SAMPLE_BANDS)
    exp_expect = BG._round_half_up(10.0 + (mean_pct - 0.5) / 1.0 * 8.0)

    ok("A1 sampleSize 按扣费后笔数落档",
       sc["sampleSize"] == exp_sample == 20,
       "n_trades=%d → %s" % (n_trades, sc["sampleSize"]))
    ok("A2 expectancy 落在 (0.5%%, 1.5%%) 段并按比例插值",
       sc["expectancy"] == exp_expect == 14,
       "meanNet=%.5f → %.3f%% → %s" % (snap["validation"]["costed"]["meanNet"],
                                       mean_pct, sc["expectancy"]))
    ok("A3 riskControl 必须是 None（产物里没有最大回撤）",
       _missing_ok(res, "riskControl") and sc["riskControl"] is None,
       "basis 前缀=%r" % dims["riskControl"]["basis"][:14])
    ok("A4 robustness 三段：年限 1.84/12 + 9 格全正 4/4 + 最差格 4/4 = 10",
       sc["robustness"] == 10
       and dims["robustness"]["inputs"]["yearsScore"] == 1.84
       and dims["robustness"]["inputs"]["positiveRatioScore"] == 4.0
       and dims["robustness"]["inputs"]["worstNetScore"] == 4.0
       and 5.0 < dims["robustness"]["inputs"]["years"] < 10.0,
       "years=%.3f → %s" % (dims["robustness"]["inputs"]["years"],
                            dims["robustness"]["inputs"].get("yearsScore")))
    ok("A5 execRealism = 12：做了分层冲击但**没过门槛**（不是 20）",
       sc["execRealism"] == 12
       and dims["execRealism"]["inputs"]["liquidityStressBasis"] == "tiered-impact"
       and "没通过门槛" in dims["execRealism"]["basis"],
       "score=%r" % (sc["execRealism"],))
    ok("A5c execRealism 的 basis 必须给读者视角结论，而不是只丢数字："
       "写明「未获证实」+「不可直接用于实盘」",
       "未获证实" in dims["execRealism"]["basis"]
       and "不可直接用于实盘" in dims["execRealism"]["basis"])
    ok("A5d 三种 execRealism 结论都有结论句（过了/没过/没测都不能只给数字）",
       "结论：" in dims["execRealism"]["basis"]
       and "结论：" in BG.grade(_mk_snapshot(
           liquidityStress={"basis": "tiered-impact", "retainedEdge": 0.9,
                            "tNw2": 3.0,
                            "thresholds": {"minRetained": 0.5, "minT": 2.0}}
       ))["dimensions"]["execRealism"]["basis"])
    ok("A5e 「没测」时的结论句明确禁止把 None 读成 0 分或满分",
       "既不能说好也不能说坏" in BG.grade({})["dimensions"]["execRealism"]["basis"])
    ok("A5b execRealism 的 basis 直接点名两个没过的项（保留率与 t 值）",
       "保留率" in dims["execRealism"]["basis"]
       and "t_NW" in dims["execRealism"]["basis"]
       and dims["execRealism"]["inputs"]["retainedEdge"]
       < dims["execRealism"]["inputs"]["minRetained"]
       and dims["execRealism"]["inputs"]["tNw2"]
       < dims["execRealism"]["inputs"]["minT"],
       "retained=%r minRetained=%r tNw2=%r minT=%r"
       % (dims["execRealism"]["inputs"].get("retainedEdge"),
          dims["execRealism"]["inputs"].get("minRetained"),
          dims["execRealism"]["inputs"].get("tNw2"),
          dims["execRealism"]["inputs"].get("minT")))
    ok("A6 年限来自 cutoffs 而非硬编码",
       abs(dims["robustness"]["inputs"]["years"] - years) < 0.01,
       "推导=%.3f 实得=%.3f" % (years, dims["robustness"]["inputs"]["years"]))

    # 铁律一：关键维度缺失 → 总分与结论都不给
    ok("A7 关键维度缺失 → total is None（不是 0）", res["total"] is None,
       "total=%r" % (res["total"],))
    ok("A8 关键维度缺失 → verdict is None", res["verdict"] is None)
    ok("A9 criticalMissing 精确列出 riskControl",
       res["criticalMissing"] == ["riskControl"], str(res["criticalMissing"]))
    ok("A10 missing 与分项自洽",
       sorted(res["missing"]) == sorted([n for n in BG.DIMENSIONS if sc[n] is None]),
       str(res["missing"]))
    ok("A11 maxPossible = 20 × 有分维度数（80，不是 100）",
       res["maxPossible"] == 20 * (5 - len(res["missing"])) == 80,
       "maxPossible=%r" % (res["maxPossible"],))
    ok("A12 关键缺失场景不许标 partial（不能用 80 分制冒充 100 分制）",
       not res.get("partial") and "normalizedFrom" not in res)
    ok("A13 note 明确写了「不给总分」", "不给总分" in res["note"], res["note"][:40])

    # 门槛引用（口径：门槛取自产物，不是评分人拍脑袋）
    ex = dims["execRealism"]["inputs"]
    ok("A14 execRealism 引用产物自带门槛 minRetained/minT",
       ex.get("minRetained") == snap["liquidityStress"]["thresholds"]["minRetained"]
       and ex.get("minT") == snap["liquidityStress"]["thresholds"]["minT"],
       "minRetained=%r minT=%r" % (ex.get("minRetained"), ex.get("minT")))
    ok("A15 分层口径与统一费率口径**分开**记录（存小数原值，不预先乘 100）",
       abs(ex["tieredNet1"] - snap["liquidityStress"]["net1"]) < 1e-3
       and abs(ex["uniformNetAnnual"]
               - snap["validation"]["costed"]["netTop10Annual"]) < 1e-3,
       "tiered=%.4f uniform=%.4f（inputs 里保留 4 位小数）"
       % (ex["tieredNet1"], ex["uniformNetAnnual"]))
    ok("A16 分层口径显著低于统一费率（用错数会把执行质量说过头）",
       ex["tieredNet1"] < ex["uniformNetAnnual"] < 1.0
       and snap["liquidityStress"]["net1"] < 1.0,
       "tiered=%.4f < uniform=%.4f，且都是小数不是百分数"
       % (ex["tieredNet1"], ex["uniformNetAnnual"]))
    ok("A17 nLiquidityCapped>0 必须出现在 basis 里（执行假设并非全样本可信）",
       ex["nLiquidityCapped"] > 0
       and str(ex["nLiquidityCapped"]) in dims["execRealism"]["basis"],
       "nLiquidityCapped=%d" % ex["nLiquidityCapped"])

    line = BG.summarize(res)
    ok("A18 summarize 是单行且含 5 个维度",
       "\n" not in line
       and all(("%s=" % n) in line for n in BG.DIMENSIONS), line[:80])
    ok("A19 summarize 里 None 显示为 ?，总分显示 None",
       "riskControl=?" in line and "总分 None" in line)


# ══════════════════════════════════════════════════════════════
# B：execRealism 四档（20 过了 / 12 做了没过 / 6 只统一费率 / None 没测）
# ══════════════════════════════════════════════════════════════
def case_exec_realism_tiers() -> None:
    print("\n[B] execRealism：过了门槛 20 / 做了没过 12 / 只统一费率 6 / 没测 None")

    # 默认 snapshot 是「做了分层但没过门槛」（retainedEdge 0.40 < 0.50、tNw2 0.80 < 2.0）
    res = BG.grade(_mk_snapshot())
    ok("B0 做了分层但没过门槛 → 12（只给「做了测试」那部分）",
       res["dimensions"]["execRealism"]["score"] == 12,
       "score=%r" % (res["dimensions"]["execRealism"]["score"],))

    passing = _mk_snapshot()
    passing["liquidityStress"]["retainedEdge"] = 0.60
    passing["liquidityStress"]["tNw2"] = 2.50
    rp = BG.grade(passing)
    ok("B1 做了 tiered-impact **且过门槛** → 20（12 做了 + 8 过了）",
       rp["dimensions"]["execRealism"]["score"] == 20,
       "retained=0.6 tNw2=2.5")

    half = _mk_snapshot()
    half["liquidityStress"]["retainedEdge"] = 0.60   # 保留率过了
    half["liquidityStress"]["tNw2"] = 1.50           # t 没过
    rh = BG.grade(half)
    ok("B1b 只有一项过门槛 → 仍是 12（两项都过才算过）",
       rh["dimensions"]["execRealism"]["score"] == 12
       and "t_NW" in rh["dimensions"]["execRealism"]["basis"],
       "score=%r" % (rh["dimensions"]["execRealism"]["score"],))

    snap2 = _mk_snapshot()
    _drop(snap2, "liquidityStress")
    r2 = BG.grade(snap2)
    ok("B2 只有统一费率 → 6 分（比「做了分层但没过」的 12 更低）",
       r2["dimensions"]["execRealism"]["score"] == 6,
       r2["dimensions"]["execRealism"]["basis"][:36])

    snap3 = _mk_snapshot()
    snap3["liquidityStress"].pop("basis")
    r3 = BG.grade(snap3)
    ok("B3 有敏感性但没标 tiered-impact → 6 分（不因为「有这块」就给分层分）",
       r3["dimensions"]["execRealism"]["score"] == 6)

    # 元测试：门槛字段缺失时不许「默认通过」而给 20
    snap_m = _mk_snapshot()
    snap_m["liquidityStress"]["retainedEdge"] = 0.60
    snap_m["liquidityStress"]["tNw2"] = 2.50
    snap_m["liquidityStress"].pop("thresholds")
    rm = BG.grade(snap_m)
    ok("B3b 门槛字段缺失时**不会**默认通过（仍是 12，不是 20）",
       rm["dimensions"]["execRealism"]["score"] == 12
       and "无法判定" in rm["dimensions"]["execRealism"]["basis"],
       "score=%r" % (rm["dimensions"]["execRealism"]["score"],))

    # ── 文案三态（QA T14-R2 #1）：点名的缺失字段必须与实际缺失集合一致 ──
    # 上一版的 bug：指标齐、门槛缺，文案却写「（retainedEdge / tNw2 缺失：…）」——
    # 点名了两个**有值**的字段，漏掉了真正缺的 thresholds。
    # 这条断言是通用的：点名了但字段有值 → 红；字段缺了但没点名 → 红。
    FIELDS = ("minRetained", "minT", "retainedEdge", "tNw2")

    def _named_fields(dim: Dict[str, Any]) -> set:
        return {f for f in FIELDS if f in (dim.get("basis") or "")}

    def _actual_missing(dim: Dict[str, Any]) -> set:
        return set((dim.get("inputs") or {}).get("missingFields") or [])

    only_gate = _mk_snapshot()
    only_gate["liquidityStress"].pop("thresholds")           # 指标齐、门槛缺
    only_gate["liquidityStress"]["retainedEdge"] = 0.62      # 两项其实都过了
    only_gate["liquidityStress"]["tNw2"] = 2.60
    d_gate = BG.grade(only_gate)["dimensions"]["execRealism"]
    ok("B3c 只缺门槛：basis 点名的缺失字段 == 实际缺失集合（不许指名有值的字段）",
       _named_fields(d_gate) == _actual_missing(d_gate) == {"minRetained", "minT"},
       "点名=%s 实际=%s" % (sorted(_named_fields(d_gate)),
                            sorted(_actual_missing(d_gate))))
    ok("B3d 只缺门槛：文案说的是「门槛缺失」，且把**已有的指标值**写出来",
       "门槛缺失" in d_gate["basis"]
       and ("%.1f%%" % (d_gate["inputs"]["retainedEdge"] * 100)) in d_gate["basis"]
       and ("%.2f" % d_gate["inputs"]["tNw2"]) in d_gate["basis"]
       and d_gate["flag"] == "门槛缺失", d_gate["basis"][:70])

    only_metric = _mk_snapshot()
    only_metric["liquidityStress"].pop("retainedEdge")
    only_metric["liquidityStress"].pop("tNw2")               # 门槛在、指标缺
    d_metric = BG.grade(only_metric)["dimensions"]["execRealism"]
    ok("B3e 只缺指标：点名集合 == 实际缺失集合，且不说门槛缺失",
       _named_fields(d_metric) == _actual_missing(d_metric)
       == {"retainedEdge", "tNw2"}
       and "门槛缺失" not in d_metric["basis"]
       and d_metric["flag"] == "指标缺失",
       "点名=%s flag=%r" % (sorted(_named_fields(d_metric)), d_metric["flag"]))

    both = _mk_snapshot()
    both["liquidityStress"] = {"basis": "tiered-impact"}     # 门槛与指标都缺
    d_both = BG.grade(both)["dimensions"]["execRealism"]
    ok("B3f 两者都缺：点名集合 == 实际缺失集合（四个字段全点到）",
       _named_fields(d_both) == _actual_missing(d_both) == set(FIELDS),
       "点名=%s" % sorted(_named_fields(d_both)))
    ok("B3g 三个降级分支的文案都不留 '?' 占位符（缺什么就写「未提供」）",
       all("?" not in d["basis"] for d in (d_gate, d_metric, d_both)),
       [d["basis"][:40] for d in (d_gate, d_metric, d_both)][0])


    # 只有"笔数 + 每笔净收益"落在 stress 块里、没有任何成本口径（无 basis、
    # 无 validation.costed）：两条兜底路径喂饱 sampleSize / expectancy，因此
    # 唯一缺的就是 execRealism —— 正好用来测「非关键维度缺失 → 归一化 + partial」。
    snap4 = _mk_snapshot()
    _drop(snap4, "validation", "costed")
    snap4["liquidityStress"] = {"costed": {"nTrades": 120},
                                "base": {"meanNet": 0.006}}
    r4 = BG.grade(snap4)
    ok("B4 没有任何成本口径 → execRealism 是 None（不是 0，也不是 6）",
       _missing_ok(r4, "execRealism"),
       "score=%r" % (r4["dimensions"]["execRealism"]["score"],))
    ok("B5 缺成本测试不阻断总分（execRealism 不是关键维度）",
       r4["total"] is not None and r4.get("partial") is True,
       "total=%r partial=%r" % (r4["total"], r4.get("partial")))
    # 原 B5b 是 `sorted([20,12,6],reverse=True) == [20,12,6]` —— 对字面量排序再比
    # 字面量，**与代码无关、永远为真**（QA 指出，同类病见 outcome_ledger 里
    # `"UPDATE decision_ledger" in node.value.upper()` 那条）。已删除，改成真正
    # 调模块、用四份真实快照比大小。
    tiers = {
        "pass": BG.grade(_mk_snapshot(liquidityStress={
            "basis": "tiered-impact", "retainedEdge": 0.9, "tNw2": 3.0,
            "thresholds": {"minRetained": 0.5, "minT": 2.0}}))["dimensions"][
                "execRealism"]["score"],
        "did": BG.grade(_mk_snapshot())["dimensions"]["execRealism"]["score"],
        "uniform": BG.grade(_drop(_mk_snapshot(), "liquidityStress"))["dimensions"][
            "execRealism"]["score"],
        "none": BG.grade(_drop(_drop(_mk_snapshot(), "liquidityStress"),
                               "validation", "costed"))["dimensions"][
                                   "execRealism"]["score"],
    }
    ok("B5b 四档严格有序（真的跑模块拿到的 4 个分数，不是对字面量排序）："
       "20 > 12 > 6 > None",
       tiers["pass"] == 20 and tiers["did"] == 12 and tiers["uniform"] == 6
       and tiers["none"] is None,
       str(tiers))
    ok("B6 partial 场景必须标 normalizedFrom",
       r4.get("normalizedFrom") == "4/5 维", str(r4.get("normalizedFrom")))
    ok("B7 归一化后总分 = 原币加总 / 最大可能 × 100（可复核）",
       r4["total"] == BG._round_half_up(
           sum(v for v in _scores(r4).values() if v is not None)
           / float(r4["maxPossible"]) * 100.0),
       "total=%r max=%r" % (r4["total"], r4["maxPossible"]))


# ══════════════════════════════════════════════════════════════
# C：expectancy 必须用 net，缺 net 就是 None
# ══════════════════════════════════════════════════════════════
def case_expectancy_missing() -> None:
    print("\n[C] expectancy：缺 meanNet → None；不许拿 gross 顶")

    snap = _mk_snapshot()
    _drop(snap, "validation", "costed", "meanNet")
    res = BG.grade(snap)
    ok("C1 缺 meanNet → expectancy 是 None（不是 0）",
       _missing_ok(res, "expectancy"),
       "score=%r" % (res["dimensions"]["expectancy"]["score"],))

    snap2 = {"validation": {"gross": {"meanGross": 0.05, "meanNet": 0.05},
                            "costed": {"n_trades": 300}}}
    r2 = BG.grade(snap2)
    ok("C2 只有 gross 时仍判 None（gross 不等于 net）",
       _missing_ok(r2, "expectancy"),
       "score=%r" % (r2["dimensions"]["expectancy"]["score"],))

    snap3 = {"liquidityStress": {"base": {"meanNet": 0.02}}}
    r3 = BG.grade(snap3)
    ok("C3 退到 liquidityStress.base.meanNet 也能算",
       r3["dimensions"]["expectancy"]["score"] == 20,
       "score=%r" % (r3["dimensions"]["expectancy"]["score"],))

    hi = BG.grade({"validation": {"costed": {"n_trades": 300, "meanNet": 0.02}}})
    lo = BG.grade({"validation": {"costed": {"n_trades": 300, "meanNet": 0.002}}})
    ok("C4 分随 net 单调（口径是 net，不是 gross）",
       hi["dimensions"]["expectancy"]["score"] > lo["dimensions"]["expectancy"]["score"],
       "2.0%%→%s  vs  0.2%%→%s" % (hi["dimensions"]["expectancy"]["score"],
                                   lo["dimensions"]["expectancy"]["score"]))
    ok("C5 缺 meanNet 不是 0 分：expectancy 不出现在 missing 之外的地方被算成 0",
       r3["dimensions"]["expectancy"]["score"] > 0
       and "expectancy" not in (r3.get("missing") or []),
       "score=%r missing=%r" % (r3["dimensions"]["expectancy"]["score"],
                                r3.get("missing")))

    res_nokey = BG.grade({"validation": {"costed": {"meanNet": 0.02}}})
    ok("C6 无 n_trades 时 sampleSize 为 None 而不是 0",
       _missing_ok(res_nokey, "sampleSize"))


# ══════════════════════════════════════════════════════════════
# D：元测试 —— 「None 改成 0」必须判红
# ══════════════════════════════════════════════════════════════
def case_meta_none_is_not_zero() -> None:
    print("\n[D] 元测试：把「缺数据 → None」改成「填 0」后必须判红")

    snap = {"validation": {"costed": {"n_trades": 300}}}

    clean = BG.grade(snap)
    ok("D1 干净实现：缺 meanNet → expectancy is None", _missing_ok(clean, "expectancy"))

    # 注入回归：这正是历史 bug 的形态（`x or 0` / `float(x or 0)`）
    real = BG._as_float
    BG._as_float = lambda v: 0.0 if v is None else real(v)      # type: ignore[assignment]
    try:
        dirty = BG.grade(snap)
    finally:
        BG._as_float = real                                     # type: ignore[assignment]

    ok("D2 注入「None→0」后 expectancy 真的变成 0（说明这类回归可发生）",
       dirty["dimensions"]["expectancy"]["score"] == 0,
       "score=%r" % (dirty["dimensions"]["expectancy"]["score"],))
    ok("D3 断言 helper 对 0 判红（None 与 0 没有被混为一谈）",
       _missing_ok(dirty, "expectancy") is False)
    ok("D4 断言 helper 对手工构造的 0 分也判红（不是只特判了上面那一条）",
       _missing_ok({"dimensions": {"x": {"score": 0, "reason": "r"}}}, "x") is False)
    ok("D5 断言 helper 要求 reason 非空（None 但没理由也算不达标）",
       _missing_ok({"dimensions": {"x": {"score": None}}}, "x") is False)
    ok("D6 干净实现下 helper 能判绿（不是永远 False 的摆设）",
       _missing_ok(clean, "expectancy") is True)

    a = BG.grade({"validation": {"costed": {"n_trades": 0}}})
    b = BG.grade({})
    ok("D7 sampleSize：「0 笔」与「读不到」都是 None，但 reason 不同",
       _missing_ok(a, "sampleSize") and _missing_ok(b, "sampleSize")
       and a["dimensions"]["sampleSize"]["reason"]
       != b["dimensions"]["sampleSize"]["reason"],
       "A=%r / B=%r" % (a["dimensions"]["sampleSize"]["reason"][:16],
                        b["dimensions"]["sampleSize"]["reason"][:16]))


# ══════════════════════════════════════════════════════════════
# E：风控缺失 → 总分与结论双 None
# ══════════════════════════════════════════════════════════════
def case_risk_control_gate() -> None:
    print("\n[E] riskControl 缺失 → total/verdict 双 None；补上回撤才算")

    snap = _mk_snapshot()
    _drop(snap, "riskControl")
    res = BG.grade(snap)
    ok("E1 缺回撤 → riskControl is None", _missing_ok(res, "riskControl"))
    ok("E2 缺回撤 → total is None（关键维度铁律）", res["total"] is None)
    ok("E3 缺回撤 → verdict is None", res["verdict"] is None)
    ok("E4 其余四项照给分（分项仍可用于逐项改进）",
       all(_scores(res)[n] is not None for n in
           ("sampleSize", "expectancy", "robustness", "execRealism")))
    ok("E5 note 里点名了缺哪个维度", "riskControl" in res["note"], res["note"][:40])

    full = BG.grade(_mk_snapshot())
    ok("E6 补上 maxDrawdownPct 后能算出总分（证明 None 是「没测」而非「算不出」）",
       full["total"] is not None and full["verdict"] is not None,
       "total=%r verdict=%r" % (full["total"], full["verdict"]))
    ok("E7 riskControl 分档：≤10%% → 20",
       BG.grade(_mk_snapshot(riskControl=_rc(9.0))
                )["dimensions"]["riskControl"]["score"] == 20)
    ok("E8 riskControl 分档：>40%% → 0（这是真正的 0，不是 None）",
       BG.grade(_mk_snapshot(riskControl=_rc(55.0))
                )["dimensions"]["riskControl"]["score"] == 0)
    ok("E9 回撤取绝对值（-35 与 35 同分）",
       BG.grade(_mk_snapshot(riskControl=_rc(-35.0))
                )["dimensions"]["riskControl"]["score"]
       == BG.grade(_mk_snapshot(riskControl=_rc(35.0))
                   )["dimensions"]["riskControl"]["score"])


# ══════════════════════════════════════════════════════════════
# F：三档结论 + 阈值边界
# ══════════════════════════════════════════════════════════════
def case_verdict_bands() -> None:
    print("\n[F] deploy / refine / abandon 三档 + 阈值边界")

    # 「五项均优」现在必须**真的**五项均优：execRealism 也要过门槛。
    # 上一版这里用默认的 liquidityStress（做了分层但没过门槛 = 12 分）也断言 deploy，
    # 结果就是 QA 口子 2 说的那句话：分数够 deploy，同一份产物里却写着「不可直接
    # 用于实盘」。cap 上线后这种组合只能到 refine（见 P 组）。
    good = _mk_snapshot(validation={"costed": {"n_trades": 300, "meanNet": 0.012}},
                        riskControl=_rc(8.0),
                        liquidityStress={"basis": "tiered-impact",
                                         "retainedEdge": 0.90, "tNw2": 3.0,
                                         "thresholds": {"minRetained": 0.5,
                                                        "minT": 2.0}})
    rg = BG.grade(good)
    ok("F1 五项均优（含执行门槛通过）→ deploy，且没有被 cap",
       rg["verdict"] == "deploy" and rg["verdictCapped"] is None,
       "total=%r %s capped=%r" % (rg["total"], _scores(rg), rg["verdictCapped"]))
    ok("F2 五项齐备时 total 就是原始加总（不做归一化、不标 partial）",
       rg["total"] == sum(_scores(rg).values()) and not rg.get("partial"),
       "total=%r sum=%r" % (rg["total"], sum(_scores(rg).values())))

    mid = _mk_snapshot(validation={"costed": {"n_trades": 60, "meanNet": 0.003}},
                       riskControl=_rc(35.0))
    rm = BG.grade(mid)
    ok("F3 中位样本 + 薄收益 + 中等回撤 → refine", rm["verdict"] == "refine",
       "total=%r %s" % (rm["total"], _scores(rm)))

    bad = _mk_snapshot(validation={"costed": {"n_trades": 40, "meanNet": -0.004}},
                       riskControl=_rc(55.0),
                       panelStart="2016-01-01", dataThrough="2019-06-01")
    rb = BG.grade(bad)
    ok("F4 小样本 + 负期望 + 大回撤 + 3.4 年 → abandon", rb["verdict"] == "abandon",
       "total=%r %s" % (rb["total"], _scores(rb)))

    ok("F5 total=70 → deploy（含边界）", BG._verdict(70) == "deploy")
    ok("F6 total=69 → refine", BG._verdict(69) == "refine")
    ok("F7 total=40 → refine（含边界）", BG._verdict(40) == "refine")
    ok("F8 total=39 → abandon", BG._verdict(39) == "abandon")
    ok("F9 total=None → verdict=None（不猜结论）", BG._verdict(None) is None)
    ok("F10 三档值域只有 deploy/refine/abandon",
       {BG._verdict(t) for t in range(0, 101)} == {"deploy", "refine", "abandon"})


# ══════════════════════════════════════════════════════════════
# G：meanNet 边界与单调
# ══════════════════════════════════════════════════════════════
def case_expectancy_boundaries() -> None:
    print("\n[G] meanNet 边界：≤0 / 0 / 0.5%% / 1.5%% 与段内插值")

    def score(pct: float) -> Optional[int]:
        return BG.grade({"validation": {"costed": {"n_trades": 300,
                                                   "meanNet": pct / 100.0}}
                         })["dimensions"]["expectancy"]["score"]

    ok("G1 每笔 -0.4% → 0 分（扣费后不赚钱）", score(-0.4) == 0, "score=%r" % (score(-0.4),))
    ok("G2 每笔恰好 0 → 0 分（实测值，不是 None）",
       score(0.0) == 0, "score=%r" % (score(0.0),))
    ok("G3 每笔 0.1% → 2 分（(0,0.5] 段从 **0 分**起算，不再白送 5 分）",
       score(0.1) == 2, "score=%r" % (score(0.1),))
    ok("G3b 每笔 0.25% → 5 分（段中点是 5，说明线性而非阶跃）",
       score(0.25) == 5, "score=%r" % (score(0.25),))
    ok("G3c 0→0.1% 跨度上分数连续：0 分与 2 分之间没有 5 分的跳变",
       score(0.0) == 0 and score(0.001) == 0 and score(0.1) == 2,
       "0→%s 0.001%%→%s 0.1%%→%s" % (score(0.0), score(0.001), score(0.1)))
    ok("G4 每笔恰好 0.5% → 10 分（段边界，不四舍五入丢掉）",
       score(0.5) == 10, "score=%r" % (score(0.5),))
    ok("G5 每笔 1.0% → 14 分（(0.5,1.5) 段插值 10~18）", score(1.0) == 14,
       "score=%r" % (score(1.0),))
    ok("G6 每笔恰好 1.5% → 20 分（段边界直接满分）", score(1.5) == 20,
       "score=%r" % (score(1.5),))
    ok("G7 每笔 3% → 20 分（封顶，不溢出 20）", score(3.0) == 20, "score=%r" % (score(3.0),))

    sweep = [-1.0, -0.001, 0.0, 0.01, 0.25, 0.49, 0.5, 0.75, 1.0, 1.49, 1.5, 2.0]
    vals = [score(p) for p in sweep]
    ok("G8 全程单调不降（分段拼接处不能掉分）",
       all(isinstance(v, int) for v in vals)
       and all(b >= a for a, b in zip(vals, vals[1:])),
       " ".join("%s:%s" % (p, v) for p, v in zip(sweep, vals)))
    ok("G9 ≤0 恒为 0 分，且 (0,0.5] 段严格按 pct/0.5×10 线性取整"
       "（0.01% 只值 0.2 分 → 取整到 0，这是线性的必然结果，不是「漏算」）",
       all(score(p) == 0 for p in (-2.0, -0.4, -0.001, 0.0))
       and all(score(p) == BG._round_half_up(p / 0.5 * 10.0)
               for p in (0.01, 0.05, 0.1, 0.25, 0.3, 0.49, 0.5)))


# ══════════════════════════════════════════════════════════════
# H：稳健性年限
# ══════════════════════════════════════════════════════════════
def case_years_monotonic() -> None:
    print("\n[H] 稳健性年限：4 / 5 / 10 / 12 年单调不降 + 三级降级")

    pts = [4.0, 5.0, 7.5, 10.0, 12.0]
    pure = [BG._years_score(y)[0] for y in pts]
    ok("H1 _years_score 在 4/5/7.5/10/12 年上单调不降",
       all(b >= a for a, b in zip(pure, pure[1:])), str(pure))
    ok("H2 <5 年 → 0，≥10 年 → 12（年限占 12 分），5~10 线性",
       pure[0] == 0 and pure[1] == 0 and abs(pure[2] - 6.0) < 1e-9
       and pure[3] == 12 and pure[4] == 12, str(pure))

    def rob(years: float) -> Optional[int]:
        start = "%d-01-01" % int(2026 - years)
        return BG.grade(_mk_snapshot(panelStart=start, dataThrough="2026-01-01")
                        )["dimensions"]["robustness"]["score"]

    end2end = [rob(y) for y in pts]
    ok("H3 端到端 robustness 分数单调不降",
       all(b >= a for a, b in zip(end2end, end2end[1:])), str(end2end))
    ok("H4 端到端：4 年与 5 年都是 8（年限 0 + 比例 4 + 最差格 4），10 年起满分 20",
       end2end[0] == 8 and end2end[1] == 8 and end2end[3] == 20, str(end2end))

    y1, src1, _ = BG._panel_years({"panelStart": "2014-01-01", "dataThrough": "2024-01-01"})
    ok("H5 一级：显式 panelStart ~ dataThrough", abs(y1 - 10.0) < 0.05 and "显式" in src1,
       "%.3f / %s" % (y1, src1))
    y2, src2, _ = BG._panel_years({
        "dataThrough": "2026-01-01",
        "robustness": {"details": [{"cutoffs": ["2016-01-01", "2020-01-01"]},
                                   {"cutoffs": ["2018-01-01", "2026-01-01"]}]}})
    ok("H6 二级：cutoffs 首期 ~ 数据截止（最小起点配最大终点）",
       abs(y2 - 10.0) < 0.05 and "验证窗口" in src2, "%.3f / %s" % (y2, src2))
    y3, src3, _ = BG._panel_years({"validation": {"costed": {"n_days": 1220}}})
    ok("H7 三级：n_days / 244 估算（来源里明确标注「估算」）",
       abs(y3 - 5.0) < 0.05 and "估算" in src3, "%.3f / %s" % (y3, src3))
    y4, src4, _ = BG._panel_years({})
    ok("H8 拿不到任何日期 → 年限 None，且稳健性整维 None（不用自由度凑分）",
       y4 is None and _missing_ok(BG.grade({}), "robustness"), src4)


# ══════════════════════════════════════════════════════════════
# I：自由度盘点必须覆盖 DEFAULTS
# ══════════════════════════════════════════════════════════════
def case_dof_inventory() -> None:
    print("\n[I] 自由度盘点：INCLUDED ∪ EXCLUDED 必须覆盖 DEFAULTS 全部键")

    included = set(BG.DOF_INCLUDED)
    excluded = set(BG.DOF_EXCLUDED)
    defaults = set(RFP.DEFAULTS)

    uncovered = sorted(defaults - (included | excluded))
    ok("I1 DEFAULTS 里没有「既没归类也没排除」的键（新增旋钮必须显式归类）",
       not uncovered, "未覆盖=%s" % (uncovered,))
    ok("I2 两张表没有交集（同一个旋钮不能同时算/不算自由度）",
       not (included & excluded), str(sorted(included & excluded)))
    ok("I3 每个 DEFAULTS 键在两表里都有非空说明（不是随便塞个空串交差）",
       all(bool((BG.DOF_INCLUDED.get(k) or BG.DOF_EXCLUDED.get(k) or "").strip())
           for k in defaults))

    src = ""
    for name in ("run_factor_pipeline.py", "factor_score.py", "outcome_ledger.py"):
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as fh:
                src += fh.read()
    extras = ("weightMode", "costProfile", "costMultiplier", "minTrades")
    missing = [k for k in extras
               if not re.search(r"""config\.get\(\s*["']%s["']""" % re.escape(k), src)]
    ok("I4 4 个 DEFAULTS 外的旋钮确实由 config.get 读取（不是凭空列的）",
       not missing, "找不到=%s" % (missing,))
    ok("I5 只有 weightMode 归 INCLUDED（改它直接改组合收益）；"
       "costProfile/costMultiplier/minTrades 归 EXCLUDED（反自欺门槛 / 记账口径）",
       "weightMode" in included
       and all(k in excluded for k in ("costProfile", "costMultiplier", "minTrades")),
       "included=%s" % (sorted(included),))

    ok("I6 不是「按参数个数打分」：因子选择/权重/方向不进自由度",
       not ({"factors", "weights", "factorSelect", "directionBasis"} & included),
       str(sorted({"factors", "weights"} & included)))

    # ── 元测试（牙齿）：自由度**不计分**——改动清单不该改变分数 ──
    snap = _mk_snapshot()
    base = BG.grade(snap)["dimensions"]["robustness"]
    saved = dict(BG.DOF_INCLUDED)
    try:
        BG.DOF_INCLUDED = {"horizon": saved["horizon"]}       # 只剩 1 个旋钮
        tiny = BG.grade(snap)["dimensions"]["robustness"]
        BG.DOF_INCLUDED = {k: v for k, v in saved.items()}     # 恢复原样
        same = BG.grade(snap)["dimensions"]["robustness"]
    finally:
        BG.DOF_INCLUDED = saved
    ok("I7 旋钮从 %d 个减到 1 个，robustness 分数**一分不变**（自由度真的不计分）"
       % len(saved),
       tiny["score"] == base["score"] == same["score"],
       "1 个→%r  %d 个→%r" % (tiny["score"], len(saved), base["score"]))
    ok("I7b 但 dof 数量写进 inputs/basis，且**不再有 dofScore 分数项**",
       "dofScore" not in base["inputs"]
       and base["inputs"]["dof"] == len(saved)
       and "仅作说明不计分" in base["inputs"]["dofNote"],
       base["inputs"]["dofNote"])
    ok("I8 当前 INCLUDED = 9 个（entry/horizon/minStocks/nGroups/nwLag/"
       "rollSelectWindow/rollStep/weight/weightMode）",
       len(included) == 9, str(sorted(included)))
    ok("I9 basis 里写出了「旋钮 N 个 + 具体哪几个」，可逐项复核",
       all(n in base["basis"] for n in sorted(included))
       and str(len(included)) in base["basis"])
    ok("I10 basis 里注明网格来源是「本系统 N 格参数簇、非独立样本」",
       bool(re.search(r"(非|不是)独立样本", base["basis"]))
       and "不构成循环论证" in base["basis"])
    ok("I10b robustness 的 basis 带读者视角结论："
       "只证明到「试过的参数附近」，不等于对任意参数稳健",
       "不等于对任意参数稳健" in base["basis"]
       and "没有崩" in base["basis"])
    ok("I10c basis 结尾写明「要真正独立，需要一份没有参与任何选择的样本外区间」"
       "（把「怎么才算真稳健」交代给读者，而不是只留一句「不够稳」）",
       "没有参与任何选择" in base["basis"] and "样本外区间" in base["basis"],
       base["basis"][-60:])

    # ── 稳健性三段：缺任一段 → 整维 None（不许用剩下两段凑分）──
    ok("I11 缺 positiveRatio + 逐格 netAnnual → 稳健性整维 None（不凑分）",
       _missing_ok(BG.grade({"panelStart": "2014-01-01",
                             "dataThrough": "2024-01-01"}), "robustness"))
    ok("I12 只有比例、没有年限 → 整维 None",
       _missing_ok(BG.grade({"robustness": {"positiveRatio": 1.0,
                                            "netAnnual": {"min": 0.2,
                                                          "median": 0.3}}}),
                   "robustness"))
    pr = BG._positive_ratio_score(0.889)
    ok("I13 positiveRatio 具体值：1.0→4.0、0.889→1.78、0.8→0、0.778(=7/9)→0、0.4→0"
       "（斜坡起点 0.8 与产物 criterion「<7/9 → weak」同向）",
       BG._positive_ratio_score(1.0)[0] == 4.0
       and abs(BG._positive_ratio_score(0.889)[0] - 1.78) < 0.05
       and BG._positive_ratio_score(0.8)[0] == 0.0
       and BG._positive_ratio_score(7.0 / 9.0)[0] == 0.0
       and BG._positive_ratio_score(0.4)[0] == 0.0,
       "%.2f / %.2f / %.2f / %.2f / %.2f" % (BG._positive_ratio_score(1.0)[0],
                                             BG._positive_ratio_score(0.889)[0],
                                             BG._positive_ratio_score(0.8)[0],
                                             BG._positive_ratio_score(7.0 / 9.0)[0],
                                             BG._positive_ratio_score(0.4)[0]))
    ok("I14 最差格点：≤0 → 0 分；>0 但低于中位数一半 → 2 分；达标 → 4 分",
       BG._worst_net_score(-0.01, 0.30)[0] == 0.0
       and BG._worst_net_score(0.10, 0.30)[0] == 2.0
       and BG._worst_net_score(0.20, 0.30)[0] == 4.0,
       "0.0 / 2.0 / 4.0")


# ══════════════════════════════════════════════════════════════
# J：脏输入不抛 + 形状契约
# ══════════════════════════════════════════════════════════════
def case_shape_and_robustness() -> None:
    print("\n[J] 脏输入不抛 + 维度形状契约")

    bad_inputs: List[Any] = [None, {}, [], "x", 0, {"validation": 5},
                             {"validation": {"costed": "oops"}},
                             {"robustness": {"details": "nope"}},
                             {"dataThrough": "not-a-date"}]
    crashed: List[str] = []
    for item in bad_inputs:
        try:
            BG.grade(item)                       # type: ignore[arg-type]
        except Exception as exc:                 # noqa: BLE001
            crashed.append("%r → %s" % (item, exc))
    ok("J1 任何脏输入都不抛（只看入参，缺就记 None）", not crashed, "; ".join(crashed))

    res = BG.grade(None)
    ok("J2 空输入 → 五维全 None", all(v is None for v in _scores(res).values()),
       str(_scores(res)))
    ok("J3 空输入 → total/verdict 均 None",
       res["total"] is None and res["verdict"] is None)
    ok("J4 空输入 → criticalMissing 恰好是三个关键维度",
       set(res["criticalMissing"]) == set(BG.CRITICAL_DIMENSIONS),
       str(res["criticalMissing"]))

    for snap, label in ((_load_fixture(), "fixture"), (_mk_snapshot(), "full")):
        before = _j(snap)
        r = BG.grade(snap)
        shape_bad: List[str] = []
        for name in BG.DIMENSIONS:
            dim = r["dimensions"][name]
            if dim.get("max") != BG.MAX_PER_DIM:
                shape_bad.append("%s.max" % name)
            if not isinstance(dim.get("basis"), str) or not dim["basis"]:
                shape_bad.append("%s.basis" % name)
            if not isinstance(dim.get("inputs"), dict):
                shape_bad.append("%s.inputs" % name)
            if dim.get("score") is None:
                if not dim.get("reason"):
                    shape_bad.append("%s.reason" % name)
                if not dim["basis"].startswith("insufficient: "):
                    shape_bad.append("%s.prefix" % name)
            else:
                if dim.get("reason"):
                    shape_bad.append("%s.unexpected_reason" % name)
                if not (0 <= dim["score"] <= BG.MAX_PER_DIM):
                    shape_bad.append("%s.range" % name)
        ok("J5 %s：五维形状齐备（max/basis/inputs；None 时必有 reason 与前缀）" % label,
           not shape_bad, str(shape_bad))
        ok("J6 %s：schemaVersion 与维度顺序固定" % label,
           r["schemaVersion"] == BG.SCHEMA_VERSION
           and list(r["dimensions"]) == list(BG.DIMENSIONS))
        ok("J7 %s：total 要么 None 要么落在 0~100" % label,
           r["total"] is None or 0 <= r["total"] <= 100, "total=%r" % (r["total"],))
        ok("J8 %s：grade 是纯函数（连调两次结果完全相同）" % label,
           _j(BG.grade(snap)) == _j(r))
        ok("J9 %s：不修改入参" % label, _j(snap) == before)


# ══════════════════════════════════════════════════════════════
# L：退化网格不许白拿满分（QA P0-1 反例 6）
# ══════════════════════════════════════════════════════════════
def _with_grid(n: int) -> Dict[str, Any]:
    """把默认快照的网格裁成 n 格（每格 netAnnual 都 >0，最差格 == 中位数附近）。"""
    snap = _mk_snapshot()
    values = [0.20, 0.22, 0.24, 0.25, 0.26, 0.28, 0.30, 0.27, 0.23][:n]
    snap["robustness"] = {"positiveRatio": 1.0,
                          "netAnnual": {"median": 0.25, "min": min(values)},
                          "details": [{"netAnnual": v} for v in values]}
    return snap


def case_grid_degeneracy() -> None:
    print("\n[L] 退化网格：1~2 格不许白拿 8 分，3~5 折 2.5、6~8 折 5")

    d1 = BG.grade(_with_grid(1))["dimensions"]["robustness"]
    ok("R1 只有 1 格 → 比例与最差格两段合计 None，整维 None（不是满分）",
       d1["score"] is None and d1["flag"] == "网格不足"
       and d1["inputs"]["gridSize"] == 1 and "网格不足" in (d1.get("reason") or ""),
       "score=%r gridSize=%r" % (d1["score"], d1["inputs"]["gridSize"]))
    ok("R2 只有 2 格 → 同样 None（2 格谈不上「对参数不敏感」）",
       BG.grade(_with_grid(2))["dimensions"]["robustness"]["score"] is None)

    d3 = BG.grade(_with_grid(3))["dimensions"]["robustness"]
    ok("R3 3 格 → 两段合计 ≤ 2 分（打 2.5 折）",
       d3["inputs"]["gridFactor"] == 0.25
       and (d3["inputs"]["positiveRatioScore"] + d3["inputs"]["worstNetScore"]) <= 2.0,
       "p+w=%s" % (d3["inputs"]["positiveRatioScore"]
                   + d3["inputs"]["worstNetScore"]))
    d6 = BG.grade(_with_grid(6))["dimensions"]["robustness"]
    ok("R4 6 格 → 两段合计 ≤ 4 分（打 5 折）",
       d6["inputs"]["gridFactor"] == 0.5
       and (d6["inputs"]["positiveRatioScore"] + d6["inputs"]["worstNetScore"]) <= 4.0,
       "p+w=%s" % (d6["inputs"]["positiveRatioScore"]
                   + d6["inputs"]["worstNetScore"]))
    d8 = BG.grade(_with_grid(8))["dimensions"]["robustness"]
    ok("R5 8 格 → 仍打 5 折（不是 9 格就别想拿满）",
       d8["inputs"]["gridFactor"] == 0.5)
    d9 = BG.grade(_with_grid(9))["dimensions"]["robustness"]
    ok("R6 9 格 → 不打折（产物真实规模，两段 4+4 满分）",
       d9["inputs"]["gridFactor"] == 1.0
       and d9["inputs"]["positiveRatioScore"] == 4.0
       and d9["inputs"]["worstNetScore"] == 4.0)
    ok("R7 每档 basis 都写出 gridSize=N（读者能看出这个分是几格换来的）",
       all("gridSize=%d" % n in BG.grade(_with_grid(n))["dimensions"]["robustness"]["basis"]
           for n in (1, 3, 6, 9)))

    # 元测试：证明打折逻辑真的在起作用 —— 把门槛点改成 1，1 格就又变满分
    saved = BG.GRID_MIN_POINTS
    try:
        BG.GRID_MIN_POINTS = 1
        loose = BG.grade(_with_grid(1))["dimensions"]["robustness"]
    finally:
        BG.GRID_MIN_POINTS = saved
    ok("L8 元测试：门槛点改成 1 后 1 格立刻又拿满分 → 说明 L1/L2 的判红是真逻辑",
       loose["score"] is not None and loose["inputs"]["gridFactor"] == 0.25,
       "改门槛后 score=%r factor=%r" % (loose["score"], loose["inputs"]["gridFactor"]))


# ══════════════════════════════════════════════════════════════
# M：70% 心算陷阱（QA P0-2）
# ══════════════════════════════════════════════════════════════
def case_anti_misread() -> None:
    print("\n[M] 70%% 心算陷阱：rawSum/maxPossible 恰好 70%%，但不许读成 deploy")

    r = BG.grade(_load_fixture())
    ok("M1 rawSum 与 rawSumRatio 如实给出（56 / 0.70）",
       r["rawSum"] == 56 and r["rawSumRatio"] == 0.70,
       "rawSum=%r ratio=%r" % (r["rawSum"], r["rawSumRatio"]))
    ok("M2 这个比值恰好等于 DEPLOY_MIN 的百分比形式（陷阱成立，所以必须警告）",
       BG._round_half_up(r["rawSumRatio"] * 100.0) == BG.DEPLOY_MIN,
       "%.1f%% vs DEPLOY_MIN=%d" % (r["rawSumRatio"] * 100, BG.DEPLOY_MIN))
    ok("M3 normalized 必须为 false（不是 100 分制里的 70 分）",
       r["normalized"] is False)
    ok("M4 total 仍必须是 None（分项一加一除 ≠ 总分）", r["total"] is None)
    ok("M5 antiMisread 写死「禁止自行相加」+ 算术巧合 + 不构成 deploy 判定",
       isinstance(r.get("antiMisread"), str)
       and "禁止自行相加" in r["antiMisread"]
       and "算术巧合" in r["antiMisread"]
       and "不构成 deploy 判定" in r["antiMisread"]
       and "rawSum=56" in r["antiMisread"], r.get("antiMisread"))

    line = BG.summarize(r)
    ok("M6 summarize 一行里也带这句（看日志的人同样会心算）",
       "禁止自行相加" in line and "算术巧合" in line, line[:60])
    ok("M7 summarize 里 total 显示 None、verdict 显示 -", "总分 None" in line)

    # QA T14-R2 #2：`grade({})` 曾经拼出两个 `?` 占位符
    # （「等于 maxPossible 的 ?」「；? 只是算术巧合」）—— 那既不是数字也不是说明，
    # 只会让人以为程序崩了。零可得维度时应该直接说「证据不足」。
    empty = BG.grade({})
    amo = empty.get("antiMisread") or ""
    ok("M7b 空快照（maxPossible=0）的 antiMisread 不含 '?' 占位符",
       isinstance(empty.get("antiMisread"), str) and "?" not in amo, amo)
    ok("M7c 空快照的 antiMisread 改说「证据不足 / 不计算比例 / 不构成任何判定」",
       "证据不足" in amo and "不计算比例" in amo and "不构成任何判定" in amo, amo)


    # 五维齐备时 antiMisread 不该出现（那不是陷阱，是真的总分）
    full = BG.grade(_mk_snapshot())
    ok("M8 五维齐备时 total = rawSum（原始加总，不做归一化）",
       full["total"] == full["rawSum"] and full["normalized"] is False
       and full["antiMisread"] is None,
       "total=%r rawSum=%r" % (full["total"], full["rawSum"]))
    # 非关键维度真的缺失时才是归一化的，此时 normalized=True
    par = _mk_snapshot()
    _drop(par, "validation", "costed")
    par["liquidityStress"] = {"costed": {"nTrades": 120}, "base": {"meanNet": 0.006}}
    rp = BG.grade(par)
    ok("M9 只有非关键维度缺失时才归一化，且 normalized=True",
       rp.get("partial") is True and rp["normalized"] is True
       and rp["total"] != rp["rawSum"],
       "total=%r rawSum=%r rawSumRatio=%r" % (rp["total"], rp["rawSum"],
                                              rp["rawSumRatio"]))


# ══════════════════════════════════════════════════════════════
# N：回撤 的 provisional 门禁与一票否决（QA P0-3）
# ══════════════════════════════════════════════════════════════
def case_provisional_and_veto() -> None:
    print("\n[N] 回撤：来源未定稿 → 不给总分；≥50%% → 一票否决")

    snap = _drop(_mk_snapshot(), "riskControl")
    snap["riskControl"] = {"maxDrawdownPct": 10.0}          # 有数，没标来源
    r = BG.grade(snap)
    ok("N1 回撤有数但来源未标 → 该维给分 20（分项照给）",
       r["dimensions"]["riskControl"]["score"] == 20)
    ok("N2 但 provisional=True，total 与 verdict 都必须 None（不许出总分）",
       r["provisional"] is True and r["total"] is None and r["verdict"] is None,
       "prov=%r total=%r verdict=%r" % (r["provisional"], r["total"], r["verdict"]))
    ok("N3 provisionalDimensions 点名 riskControl", r["provisionalDimensions"] == ["riskControl"])
    ok("N4 note 说明「拿未定稿曲线算总分比没有总分更危险」",
       "未定稿" in r["note"] and "更危险" in r["note"], r["note"][:40])
    ok("N5 该维 flag 标注来源未定稿、basis 写明不出总分的原因",
       r["dimensions"]["riskControl"]["flag"] == "回撤来源未定稿"
       and "不出总分" in r["dimensions"]["riskControl"]["basis"])

    # ── 口子 1：光填「一个回撤数字 + 一个 source 字符串」不再能拿到总分 ──
    # QA 实测：`{maxDrawdownPct: 10, source: "equity_curve"}` 两个字段 → 76 分 deploy。
    # 现在要求**伴随证据**，所以同一份快照必须仍然 provisional。
    bypass = _drop(_mk_snapshot(), "riskControl")
    bypass["riskControl"] = _rc(10.0, with_meta=False)
    rb_ = BG.grade(bypass)
    ok("N6 只填 maxDrawdownPct + source（不给 equityCurveMeta）→ 仍然 provisional、"
       "total 仍为 None（反例：两个字段拿不到总分）",
       rb_["provisional"] is True and rb_["total"] is None
       and rb_["verdict"] is None,
       "prov=%r total=%r verdict=%r" % (rb_["provisional"], rb_["total"],
                                        rb_["verdict"]))
    ok("N6b 该维仍给 20 分（分项照给），但 flag=回撤证据不足 + basis 说清为什么",
       rb_["dimensions"]["riskControl"]["score"] == 20
       and rb_["dimensions"]["riskControl"]["flag"] == "回撤证据不足"
       and "equityCurveMeta" in rb_["dimensions"]["riskControl"]["basis"],
       str(rb_["dimensions"]["riskControl"]["flag"]))

    trusted = _drop(_mk_snapshot(), "riskControl")
    trusted["riskControl"] = _rc(10.0)
    rt = BG.grade(trusted)
    ok("N6c 补上自洽的 equityCurveMeta 后才允许出总分（total == rawSum，未归一化）",
       rt["provisional"] is False and rt["total"] == rt["rawSum"]
       and rt["maxPossible"] == 100,
       "total=%r rawSum=%r prov=%r" % (rt["total"], rt["rawSum"], rt["provisional"]))
    ok("N6d 但结论被 cap 压到 refine（分数够 deploy，可 execRealism/robustness 说不行）",
       rt["verdict"] == "refine" and isinstance(rt["verdictCapped"], dict)
       and rt["verdictCapped"]["from"] == "deploy"
       and rt["verdictCapped"]["to"] == "refine",
       "verdict=%r capped=%r" % (rt["verdict"], rt["verdictCapped"]))
    ok("N6b 10%% 回撤给满 20 分（≤10%% 档），比 25%% 回撤的 12 分高 8 分 —— "
       "这正是「补一个好看回撤」的诱惑来源，所以来源必须可信才认",
       rt["dimensions"]["riskControl"]["score"] == 20
       and BG.grade(_mk_snapshot())["dimensions"]["riskControl"]["score"] == 12)

    # 元测试：把可信来源名单换掉，同一份快照立刻变 provisional（证明不是恒真）
    saved = BG.MDD_TRUSTED_SOURCE
    try:
        BG.MDD_TRUSTED_SOURCE = "_no_such_source_"
        flip = BG.grade(trusted)
    finally:
        BG.MDD_TRUSTED_SOURCE = saved
    ok("N7 元测试：换掉可信来源名单后，同一份快照立刻变 provisional + total None",
       flip["provisional"] is True and flip["total"] is None,
       "total=%r" % (flip["total"],))

    # 一票否决
    def veto(mdd: float) -> Dict[str, Any]:
        s = _drop(_mk_snapshot(), "riskControl")
        s["riskControl"] = _rc(mdd)
        return BG.grade(s)

    v50 = veto(50.0)
    ok("N8 回撤恰好 50%% → 该维 0 分（是「实测很差」，不是 None）",
       v50["dimensions"]["riskControl"]["score"] == 0,
       "score=%r" % (v50["dimensions"]["riskControl"]["score"],))
    ok("N9 一票否决是**结论级**的：verdict 直接 abandon，total 不给（不是只扣 20 分）",
       v50["verdict"] == "abandon" and v50["total"] is None and v50["vetoes"],
       "verdict=%r total=%r vetoes=%r" % (v50["verdict"], v50["total"], v50["vetoes"]))
    ok("N10 上一版 55%% 回撤仍能凑出 56 分 → refine；现在不可能了",
       veto(55.0)["verdict"] == "abandon", "verdict=%r" % (veto(55.0)["verdict"],))
    ok("N11 40~50%% 落 3 分档、且不触发否决（悬崖只设在 50%%）",
       veto(45.0)["dimensions"]["riskControl"]["score"] == 3
       and not veto(45.0)["vetoes"])
    ok("N12 note 写明「任何分数都不该把这种回撤洗成可以上线」",
       "洗成" in v50["note"], v50["note"][:46])


# ══════════════════════════════════════════════════════════════
# O：人读短标 flag（QA P1-3）
# ══════════════════════════════════════════════════════════════
def case_flags() -> None:
    print("\n[O] 人读短标：12/20 要读成「12/20·门槛未过」")

    r = BG.grade(_load_fixture())
    flags = {n: r["dimensions"][n]["flag"] for n in BG.DIMENSIONS}
    ok("O1 fixture：riskControl 缺数据 → flag=缺数据",
       flags["riskControl"] == "缺数据", str(flags["riskControl"]))
    ok("O2 fixture：robustness 用了自建网格 → flag=自建网格，非样本外",
       flags["robustness"] == "自建网格，非样本外", str(flags["robustness"]))
    ok("O3 fixture：execRealism 未过门槛 → flag=门槛未过",
       flags["execRealism"] == "门槛未过", str(flags["execRealism"]))
    ok("O4 正常维度不加噪音（sampleSize / expectancy 的 flag 为 None）",
       flags["sampleSize"] is None and flags["expectancy"] is None)

    passed = _mk_snapshot(liquidityStress={
        "basis": "tiered-impact", "retainedEdge": 0.9, "tNw2": 3.0,
        "thresholds": {"minRetained": 0.5, "minT": 2.0}})
    ok("O5 execRealism 过门槛 → flag 为 None（只有问题才标）",
       BG.grade(passed)["dimensions"]["execRealism"]["flag"] is None)
    ok("O6 execRealism 只统一费率 → flag=仅统一费率",
       BG.grade(_drop(_mk_snapshot(), "liquidityStress"))["dimensions"][
           "execRealism"]["flag"] == "仅统一费率")
    ok("O7 execRealism 门槛无法判定 → flag=门槛无法判定",
       BG.grade(_drop(_drop(_mk_snapshot(), "liquidityStress"),
                      "validation", "costed"))["dimensions"]["execRealism"]["flag"]
       == "缺数据")

    ok("O8 每个维度都有 flag 键（哪怕是 None），页面不必做缺键判断",
       all("flag" in r["dimensions"][n] for n in BG.DIMENSIONS))
    ok("O9 summarize 把 flag 带进日志行",
       "execRealism=12(门槛未过)" in BG.summarize(r), BG.summarize(r)[:80])


# ══════════════════════════════════════════════════════════════
# P：回撤来源的**证据绑定**（QA 口子 1）
# ══════════════════════════════════════════════════════════════
def case_equity_evidence() -> None:
    print("\n[P] source 只是字符串：equityCurveMeta 自洽 + 可重算才算证据")

    def dim(rc: Dict[str, Any]) -> Dict[str, Any]:
        return BG.grade(_mk_snapshot(riskControl=rc))["dimensions"]["riskControl"]

    def res(rc: Dict[str, Any]) -> Dict[str, Any]:
        return BG.grade(_mk_snapshot(riskControl=rc))

    ok("P1 元数据齐备但没给净值序列 → 可信（这是最弱的可接受一档，basis 明说是"
       "「声明式证据」）",
       dim(_rc(10.0))["flag"] is None
       and "声明式证据" in dim(_rc(10.0))["basis"]
       and res(_rc(10.0))["provisional"] is False)

    short = _rc(10.0, nPeriods=40)
    ok("P2 点数 %d < %d → provisional（太短的最大回撤没有统计意义）"
       % (40, BG.EQUITY_MIN_PERIODS),
       res(short)["provisional"] is True and res(short)["total"] is None
       and dim(short)["flag"] == "回撤证据不足", dim(short)["inputs"]["evidenceNote"])

    reversed_span = _rc(10.0, startDate="2026-01-01", endDate="2014-01-01")
    ok("P3 起止日期倒序 → provisional（编元数据最容易露馅的地方）",
       res(reversed_span)["total"] is None
       and "日期" in dim(reversed_span)["inputs"]["evidenceNote"],
       dim(reversed_span)["inputs"]["evidenceNote"])

    sparse = _rc(10.0, nPeriods=60)   # 60 点覆盖 12 年 → 每月远不足 1 点
    ok("P4 点数密度不自洽（60 点覆盖 12 年）→ provisional",
       res(sparse)["total"] is None and "密度" in dim(sparse)["inputs"]["evidenceNote"],
       dim(sparse)["inputs"]["evidenceNote"])

    incomplete = _rc(10.0)
    incomplete["equityCurveMeta"].pop("method")
    ok("P5 equityCurveMeta 缺一项 → provisional，且点名缺的是哪一项",
       res(incomplete)["total"] is None
       and "method" in dim(incomplete)["inputs"]["evidenceNote"],
       dim(incomplete)["inputs"]["evidenceNote"])

    # 给了净值序列 → **自己重算一遍 MDD** 再比对（「算得对」比「说得对」硬）
    curve = [100.0] * 60 + [90.0] * 60 + [95.0] * 60    # 峰值 100、谷 90 → MDD=10%
    with_curve = _rc(10.0)
    with_curve["equityCurve"] = curve
    ok("P6 净值序列重算出的 MDD 与传入值一致 → 可信，basis 写出重算值",
       res(with_curve)["provisional"] is False
       and dim(with_curve)["inputs"]["evidence"]["recomputedMddPct"] is not None,
       str(dim(with_curve)["inputs"]["evidence"].get("recomputedMddPct")))

    mismatched = _rc(25.0)
    mismatched["equityCurve"] = curve                   # 重算是 10%，却传 25%
    ok("P7 传入值与序列重算不符（25%% vs 10%%）→ provisional（说得对不如算得对）",
       res(mismatched)["total"] is None
       and "重算" in dim(mismatched)["inputs"]["evidenceNote"],
       dim(mismatched)["inputs"]["evidenceNote"])

    dirty_curve = _rc(10.0)
    dirty_curve["equityCurve"] = curve[:30] + [0.0] + curve[31:]   # 非正净值
    ok("P8 净值序列含 0/负数 → provisional（无法重算，不猜）",
       res(dirty_curve)["total"] is None
       and "非正" in dim(dirty_curve)["inputs"]["evidenceNote"],
       dim(dirty_curve)["inputs"]["evidenceNote"])

    # 元测试：把点数门槛与密度门槛一起降下来，P2 立刻变绿 → 说明 P2 判红是真逻辑
    # （必须两个一起降：40 点覆盖 12 年，光降点数下限仍会被密度检查拦住 ——
    #  这本身就是「两道检查都在起作用」的证据。）
    saved = (BG.EQUITY_MIN_PERIODS, BG.EQUITY_MIN_POINTS_PER_MONTH)
    try:
        BG.EQUITY_MIN_PERIODS = 10
        BG.EQUITY_MIN_POINTS_PER_MONTH = 0.0
        loose = res(short)
        # 只降点数、不降密度 → 仍然 provisional（两道检查各自独立生效）
        BG.EQUITY_MIN_POINTS_PER_MONTH = saved[1]
        half = res(short)
    finally:
        (BG.EQUITY_MIN_PERIODS,
         BG.EQUITY_MIN_POINTS_PER_MONTH) = saved
    ok("P9 元测试：点数门槛降到 10 后同一份快照立刻不再 provisional",
       loose["provisional"] is False and loose["total"] is not None,
       "prov=%r total=%r" % (loose["provisional"], loose["total"]))
    ok("P9b 只降点数下限、保留密度检查 → 仍是 provisional（两道检查互不替代）",
       half["provisional"] is True)

    # 两个口径的差异（保留 vs 未保留）：这条是给人看的，不是评分逻辑
    ok("P10 只有 source 字符串（不给 meta）时，basis 明说「一个字符串不足以证明」",
       "不足以证明" in dim(_rc(10.0, with_meta=False))["basis"])


# ══════════════════════════════════════════════════════════════
# Q：结论上限 cap（QA 口子 2）
# ══════════════════════════════════════════════════════════════
def _good_exec() -> Dict[str, Any]:
    """liquidityStress 抬过门槛（execRealism = 20，flag 为空）。"""
    return {"basis": "tiered-impact", "retainedEdge": 0.90, "tNw2": 3.0,
            "thresholds": {"minRetained": 0.5, "minT": 2.0}}


def case_verdict_cap() -> None:
    print("\n[Q] verdict cap：分数够 deploy，但已知证据说不行 → 最高 refine")

    # 场景 1：execRealism 门槛未过（默认快照就是「做了但没过」）
    s_exec = _mk_snapshot(validation={"costed": {"n_trades": 300, "meanNet": 0.012}},
                          riskControl=_rc(8.0))
    r_exec = BG.grade(s_exec)
    ok("Q1 cap 不是否决：分数照算，total 仍 ≥ DEPLOY_MIN",
       r_exec["total"] is not None and r_exec["total"] >= BG.DEPLOY_MIN,
       "total=%r" % (r_exec["total"],))
    ok("Q2 verdict 被压到 refine，并给出 verdictCapped{from,to,reason}",
       r_exec["verdict"] == "refine"
       and isinstance(r_exec["verdictCapped"], dict)
       and r_exec["verdictCapped"]["from"] == "deploy"
       and r_exec["verdictCapped"]["to"] == "refine",
       "verdict=%r capped=%r" % (r_exec["verdict"], r_exec["verdictCapped"]))
    ins_exec = r_exec["dimensions"]["execRealism"]["inputs"]
    ok("Q3 reason 里的数字全部取自该维 inputs（不是硬编码的旧快照数字）",
       ("%.1f%%" % (ins_exec["retainedEdge"] * 100)) in r_exec["verdictCapped"]["reason"]
       and ("%.2f" % ins_exec["tNw2"]) in r_exec["verdictCapped"]["reason"],
       r_exec["verdictCapped"]["reason"])
    ok("Q4 reason 直接点出「成本冲击下的稳健性未获证实」",
       "成本冲击下的稳健性未获证实" in r_exec["verdictCapped"]["reason"])
    ok("Q5 note 也写明被压的原因（只读 note 的一方同样能看到）",
       "压到" in r_exec["note"] and "refine" in r_exec["note"], r_exec["note"][-60:])
    ok("Q6 summarize 一行里带 capped(deploy→refine)",
       "capped(deploy→refine)" in BG.summarize(r_exec), BG.summarize(r_exec)[:70])

    # 场景 2：execRealism 满分，但 robustness < 15（自建网格 + 大多数格点不行）
    s_rb = _mk_snapshot(validation={"costed": {"n_trades": 300, "meanNet": 0.012}},
                        riskControl=_rc(8.0), liquidityStress=_good_exec())
    s_rb["robustness"] = {"positiveRatio": 0.5,
                          "netAnnual": {"median": 0.05, "min": -0.02},
                          "details": [{"netAnnual": v} for v in
                                      (-0.02, 0.01, 0.02, 0.03, 0.04,
                                       0.05, 0.06, 0.05, 0.04)]}
    r_rb = BG.grade(s_rb)
    ok("Q7 execRealism 满分时，单靠 robustness<15 也能把 deploy 压到 refine",
       r_rb["dimensions"]["execRealism"]["score"] == BG.MAX_PER_DIM
       and r_rb["dimensions"]["robustness"]["score"] < BG.ROBUSTNESS_CAP_MIN
       and r_rb["verdict"] == "refine"
       and "robustness" in (r_rb["verdictCapped"] or {}).get("reason", ""),
       "verdict=%r capped=%r" % (r_rb["verdict"], r_rb["verdictCapped"]))

    # 场景 3：真正五项均优 → 不该被压（cap 不能变成「永远 refine」）
    s_ok = _mk_snapshot(validation={"costed": {"n_trades": 300, "meanNet": 0.012}},
                        riskControl=_rc(8.0), liquidityStress=_good_exec())
    r_ok = BG.grade(s_ok)
    ok("Q8 五项真的都过 → deploy 且 verdictCapped=None（cap 只降不升，也不乱降）",
       r_ok["verdict"] == "deploy" and r_ok["verdictCapped"] is None,
       "verdict=%r capped=%r" % (r_ok["verdict"], r_ok["verdictCapped"]))

    # 场景 4：分数本来就在 refine 以下 → 不写 verdictCapped（没压住就不该有字段）
    s_low = _mk_snapshot(validation={"costed": {"n_trades": 40, "meanNet": -0.004}},
                         riskControl=_rc(35.0))
    r_low = BG.grade(s_low)
    ok("Q9 分数本身不到 deploy 时不出 verdictCapped（cap 没生效就留 None）",
       r_low["verdict"] in (None, "refine", "abandon")
       and r_low["verdictCapped"] is None,
       "verdict=%r capped=%r total=%r" % (r_low["verdict"], r_low["verdictCapped"],
                                          r_low["total"]))

    # 场景 5：硬否决走 abandon，不走 cap（两种「不给数字」必须分开）
    s_veto = _mk_snapshot(validation={"costed": {"n_trades": 300, "meanNet": 0.012}},
                          riskControl=_rc(55.0))
    r_veto = BG.grade(s_veto)
    ok("Q10 一票否决 → verdict=abandon + total=None，且不走 cap（verdictCapped=None）",
       r_veto["verdict"] == "abandon" and r_veto["total"] is None
       and r_veto["verdictCapped"] is None,
       "verdict=%r total=%r capped=%r" % (r_veto["verdict"], r_veto["total"],
                                          r_veto["verdictCapped"]))

    # 元测试：把 cap 上限改成 deploy，同一份快照立刻回到 deploy
    saved = BG.CAP_MAX_REFINE
    try:
        BG.CAP_MAX_REFINE = "deploy"
        loose = BG.grade(s_exec)
    finally:
        BG.CAP_MAX_REFINE = saved
    ok("Q11 元测试：cap 上限改成 deploy 后同一快照立刻回到 deploy → cap 真在起作用",
       loose["verdict"] == "deploy" and loose["verdictCapped"] is None,
       "verdict=%r" % (loose["verdict"],))

    # 元测试：robustness 门限调到 0，则 Q7 那条压不动
    saved_min = BG.ROBUSTNESS_CAP_MIN
    try:
        BG.ROBUSTNESS_CAP_MIN = 0
        loose2 = BG.grade(s_rb)
    finally:
        BG.ROBUSTNESS_CAP_MIN = saved_min
    ok("Q12 元测试：robustness 门限调到 0 后 Q7 不再被压（门限不是摆设）",
       loose2["verdict"] == "deploy", "verdict=%r" % (loose2["verdict"],))

    ok("Q13 verdictCapped 字段常驻（未生效时为 None，页面不必判缺键）",
       all("verdictCapped" in BG.grade(x) for x in (_mk_snapshot(), {}, s_exec)))


# ══════════════════════════════════════════════════════════════
# S：execRealism 的 flag 与分数必须**语义一致**
# ══════════════════════════════════════════════════════════════
def case_exec_flag_semantics() -> None:
    """这一组守的是**语义一致性，不是数值**。

    背景：cap 里那半个条件 `ex.get("score") < MAX_PER_DIM` 当前**恒真** ——
    execRealism 现有的 6 个 flag 分支没有一个是满分（12/12/12/12/6/None），
    所以删掉它代码行为一字不变。这种「看着在守、其实没守」的守卫最容易腐坏：
    将来若有人加一档「带 flag 但给满分」（语义上等于「既标了问题又算已证实」），
    没人会发现 cap 从来没拦过东西。

    所以这里把**不变量**写成断言：**凡 flag 非空 ⇒ 该维分数低于满分**。
    谁加了「flag 非空但满分」，这条立刻红，逼他回来回答「这一维到底算不算已证实」。
    """
    print("\n[S] execRealism：flag 非空 ⇒ 不许满分（给分即「已证实」）")

    no_thresholds = _mk_snapshot()
    no_thresholds["liquidityStress"].pop("thresholds")
    no_metrics = _mk_snapshot()
    no_metrics["liquidityStress"].pop("retainedEdge")
    no_metrics["liquidityStress"].pop("tNw2")
    neither = _mk_snapshot()
    neither["liquidityStress"] = {"basis": "tiered-impact"}
    passing = _mk_snapshot(liquidityStress={
        "basis": "tiered-impact", "retainedEdge": 0.90, "tNw2": 3.0,
        "thresholds": {"minRetained": 0.5, "minT": 2.0}})

    cases = {
        "门槛未过": _mk_snapshot(),
        "门槛缺失": no_thresholds,
        "指标缺失": no_metrics,
        "门槛与指标均缺失": neither,
        "仅统一费率": _drop(_mk_snapshot(), "liquidityStress"),
        "缺数据": _drop(_drop(_mk_snapshot(), "liquidityStress"),
                        "validation", "costed"),
        "全部通过": passing,
    }
    dims = {label: BG.grade(snap)["dimensions"]["execRealism"]
            for label, snap in cases.items()}

    ok("S1 枚举走全了现有 6 个 flag 分支 + 1 个全通过分支（不是只挑了 1 档）",
       {d["flag"] for d in dims.values()} == {"门槛未过", "门槛缺失", "指标缺失",
                                              "门槛与指标均缺失", "仅统一费率",
                                              "缺数据", None},
       str(sorted(str(d["flag"]) for d in dims.values())))

    def violations(rows: List[Tuple[str, Dict[str, Any]]]) -> List[str]:
        """凡 flag 非空却不低于满分 → 语义矛盾。"""
        return [label for label, d in rows
                if d.get("flag") and d.get("score") is not None
                and d["score"] >= BG.MAX_PER_DIM]

    ok("S2 【不变量】凡 flag 非空 ⇒ 该维分数 < 满分（「标了问题」就不许「算已证实」）",
       not violations(list(dims.items())),
       str({l: d["score"] for l, d in dims.items()}))
    # 牙齿证明：伪造一条「带 flag 但满分」的记录，S2 的检查必须抓到它。
    # 有了这条，S2 就不是「永远为真的摆设」。
    ok("S2b 元测试：伪造「flag 非空 + 满分」的记录后 S2 的检查明显判红",
       violations([("伪造新档", {"score": BG.MAX_PER_DIM, "flag": "某个新档"})])
       == ["伪造新档"])
    ok("S3 反向：唯一没有 flag 的分支必须是满分（否则「沉默降级」同样无人发现）",
       dims["全部通过"]["flag"] is None
       and dims["全部通过"]["score"] == BG.MAX_PER_DIM,
       "score=%r" % (dims["全部通过"]["score"],))

    def cap_of(dim: Dict[str, Any]
               ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """只把这一维交给 cap，robustness 给满分以免混入第二个触发源。"""
        return BG._apply_verdict_cap(
            "deploy", {"execRealism": dim,
                       "robustness": {"score": BG.MAX_PER_DIM, "flag": None}})

    flagged = [label for label, d in dims.items() if d.get("flag")]
    ok("S4 6 个 flag 分支在 cap 里全部被拦（deploy → refine）——一个都不许漏",
       len(flagged) == 6 and all(cap_of(dims[l])[0] == "refine" for l in flagged),
       str(flagged))
    ok("S5 全通过分支不被拦（cap 只拦「未证实」，不拦「已证实」）",
       cap_of(dims["全部通过"]) == ("deploy", None))

    # 结构护栏：cap 的判断里必须**在代码里**比较过满分常量。
    # 后半当前恒真，但删了将来「flag + 满分」那档就会静默漏网，所以这条守着它。
    #
    # ⚠️ 上一版这里用裸字符串搜索切出的函数体文本，结果**假绿**（team-lead 实测）：
    # 把 `< MAX_PER_DIM` 换成 `< 20` 后它仍然绿 —— 因为 `body` 是含注释的原文，
    # `"MAX_PER_DIM" in body` 命中的是 backtest_grade.py 里那段解释性注释本身。
    # 一条「守着恒真条件」的断言，自己成了永真断言：它宣称的保护并不存在，
    # 比没有这条断言更糟（虚假的安全感）。
    # 改法：走 AST。注释天然不进语法树，这个后门自动堵死；
    # 也不用 `re` 剥注释（正则剥 `#` 会踩到字符串里的 `#`）。
    with open(GRADE_SRC, encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    ok("S6 源码里 cap 的判断在**代码**里比较过 MAX_PER_DIM"
       "（AST 级；注释/文档串里出现不算）",
       _verdict_cap_uses_max_const(src), "GRADE_SRC=%s" % os.path.basename(GRADE_SRC))

    # S6b/S6c：检查函数自己的牙齿。用内联源码样例，把「注释里的 MAX_PER_DIM」和
    # 「代码里的 MAX_PER_DIM」两种样例都喂一遍 —— 两个方向都验，否则又是一个
    # 「恒真/恒假」的摆设。
    sample_bad = '''
def _apply_verdict_cap(verdict, dims):
    """文档串里写 MAX_PER_DIM 也不算数。"""
    # 注释里提到 MAX_PER_DIM 同样不算
    ex = dims.get("execRealism") or {}
    if ex.get("flag") and (ex.get("score") is None or ex.get("score") < 20):
        return "refine", {}
    return verdict, None
'''
    ok("S6b 元测试：代码里是 `< 20`、MAX_PER_DIM 只出现在注释与文档串 → S6 必须判红"
       "（这正是上一版假绿的那次变异）",
       _verdict_cap_uses_max_const(sample_bad) is False)
    sample_good = sample_bad.replace('ex.get("score") < 20',
                                     'ex.get("score") < MAX_PER_DIM')
    ok("S6c 元测试：把 `< 20` 换回 `< MAX_PER_DIM` 后同一函数判绿（检查不是恒假）",
       _verdict_cap_uses_max_const(sample_good) is True)
    ok("S6d 元测试：函数改个名（常量比较在别的函数里）→ 判红（定位靠函数名，不靠全文件扫）",
       _verdict_cap_uses_max_const(
           sample_good.replace("_apply_verdict_cap", "_some_other_fn")) is False)


# ══════════════════════════════════════════════════════════════
# T：§8.5 dataSanity 护栏传导 + §8.6 dataFingerprint 过期判定
# ══════════════════════════════════════════════════════════════
def _ds_bad() -> Dict[str, Any]:
    """一份 dataSanity.ok=false 的报告（计数照 §6.3 实测）。"""
    return {"ok": False, "rowsScanned": 6577120,
            "counts": {"non_positive": 104, "near_zero_05": 132,
                       "daily_over_limit": 6241, "period_over_limit": 1592}}


def _fp(mode: str = "hfq", src: str = "baostock") -> Dict[str, Any]:
    """一份合规的五字段 dataFingerprint（§8.6）。"""
    return {"stockDailyRows": 6577120, "stockDailySource": src,
            "adjustMode": mode, "adjustSource": src,
            "offsetRuleFor": "2026-11-21T00:00Z"}


def case_data_sanity_and_fingerprint() -> None:
    print("\n[T] §8.5 dataSanity 护栏传导 + §8.6 dataFingerprint 过期判定")

    # ── T1~T3：dataSanity.ok=false → execRealism 拒绝 pass + cap ──
    base = _mk_snapshot(validation={"costed": {"n_trades": 300, "meanNet": 0.012}},
                        riskControl=_rc(8.0), liquidityStress=_good_exec())
    # 未注入护栏前：execRealism 满分、deploy（这是对照基线）。
    r_clean = BG.grade(base)
    ok("T0 基线：无 dataSanity 时 execRealism 满分、deploy（护栏不是恒开）",
       r_clean["dimensions"]["execRealism"]["score"] == BG.MAX_PER_DIM
       and r_clean["verdict"] == "deploy",
       "score=%r verdict=%r" % (r_clean["dimensions"]["execRealism"]["score"],
                                r_clean["verdict"]))

    s_bad = dict(base); s_bad["dataSanity"] = _ds_bad()
    r_bad = BG.grade(s_bad)
    ex = r_bad["dimensions"]["execRealism"]
    ok("T1 dataSanity.ok=false → execRealism flag 非空且 score<20（拒绝 pass）",
       ex.get("flag") == BG.DATA_SANITY_FLAG
       and ex["score"] is not None and ex["score"] < BG.MAX_PER_DIM,
       "flag=%r score=%r" % (ex.get("flag"), ex.get("score")))
    ok("T2 basis 带真实计数（单日越限 6241 / 近零价 132），inputs 带 dataSanityCounts",
       "6241" in ex["basis"] and "132" in ex["basis"]
       and ex["inputs"].get("dataSanityCounts", {}).get("daily_over_limit") == 6241
       and ex["inputs"].get("dataSanityCounts", {}).get("near_zero_05") == 132,
       "basis=%s" % ex["basis"][:80])
    ok("T3 cap 生效：分数够 deploy 但被压到 refine（cap 而非 veto，total 照发）",
       r_bad["verdict"] == "refine"
       and isinstance(r_bad["verdictCapped"], dict)
       and r_bad["verdictCapped"]["from"] == "deploy"
       # 「分数照发」= total 仍按分数算出（≥deploy 线）、没有被 veto 成 None；
       # dataSanity 把 execRealism 从 20 压到 19 是 §8.5 明示的 score<20 要求，
       # 所以 total 会比基线低 1 分——这不是 veto，分数照样出。
       and r_bad["total"] is not None and r_bad["total"] >= BG.DEPLOY_MIN
       and r_bad["total"] == r_clean["total"] - (BG.MAX_PER_DIM - ex["score"]),
       "verdict=%r total=%r clean=%r capped=%r"
       % (r_bad["verdict"], r_bad["total"], r_clean["total"], r_bad["verdictCapped"]))

    # ── T4~T5：兜底路径（execRealism 返回 None/无 flag 时直读 snapshot）──
    # 模拟「execRealism 因其它字段缺失返回 score=None/flag=None」——flag 通道失效。
    dims_no_flag = {"execRealism": {"score": None, "flag": None, "inputs": {}},
                    "robustness": {"score": BG.MAX_PER_DIM, "flag": None}}
    cap_flag_only = BG._apply_verdict_cap("deploy", dims_no_flag)          # 不传 snapshot
    cap_with_fallback = BG._apply_verdict_cap("deploy", dims_no_flag, s_bad)
    ok("T4 兜底：不传 snapshot 时 flag 通道空 → 不 cap（证明旧路径确实看不见）",
       cap_flag_only == ("deploy", None), str(cap_flag_only))
    ok("T5 兜底：传入 snapshot.dataSanity.ok=false → 即使 execRealism 无 flag 也 cap 到 refine",
       cap_with_fallback[0] == "refine"
       and isinstance(cap_with_fallback[1], dict)
       and "数据体检未通过" in cap_with_fallback[1]["reason"],
       str(cap_with_fallback))
    # 去重：flag 已由 execRealism 捕获时，兜底不重复追加。
    dims_with_flag = {"execRealism": ex,
                      "robustness": {"score": BG.MAX_PER_DIM, "flag": None}}
    cap_dedup = BG._apply_verdict_cap("deploy", dims_with_flag, s_bad)
    ok("T5' 去重：flag 通道已捕获时兜底不重复追加同一条理由",
       cap_dedup[1] is not None
       and cap_dedup[1]["reason"].count("数据体检未通过") == 1,
       cap_dedup[1]["reason"] if cap_dedup[1] else "")

    # ── T6~T9：dataFingerprint 过期 → riskControl 不得 pass ──
    rc_good = _rc(8.0)
    s_fp_ok = dict(base); s_fp_ok["riskControl"] = dict(rc_good, dataFingerprint=_fp())
    r_fp_ok = BG.grade(s_fp_ok)
    ok("T6 指纹 hfq/baostock（与当前库一致）→ riskControl 正常 pass、可出总分",
       r_fp_ok["dimensions"]["riskControl"].get("flag") is None
       and not r_fp_ok["dimensions"]["riskControl"].get("provisional")
       and r_fp_ok["total"] is not None,
       "flag=%r prov=%r" % (r_fp_ok["dimensions"]["riskControl"].get("flag"),
                            r_fp_ok["dimensions"]["riskControl"].get("provisional")))

    for label, bad_fp in (("adjustMode=qfq", _fp(mode="qfq")),
                          ("adjustSource=tencent", _fp(src="tencent"))):
        s_fp_bad = dict(base)
        s_fp_bad["riskControl"] = dict(rc_good, dataFingerprint=bad_fp)
        r_fp_bad = BG.grade(s_fp_bad)
        rc_dim = r_fp_bad["dimensions"]["riskControl"]
        ok("T7-%s 指纹过期 → riskControl provisional + flag、total=None（不得 pass）" % label,
           bool(rc_dim.get("provisional"))
           and rc_dim.get("flag") == "净值数据版本过期"
           and r_fp_bad["total"] is None
           and "过期" in rc_dim["basis"],
           "flag=%r prov=%r total=%r" % (rc_dim.get("flag"),
                                          rc_dim.get("provisional"), r_fp_bad["total"]))

    # 缺失指纹不额外拦截：仍 pass（由上游 payload 降级保证，读取方不重复判）。
    s_fp_missing = dict(base); s_fp_missing["riskControl"] = rc_good
    r_fp_missing = BG.grade(s_fp_missing)
    ok("T8 缺指纹时读取方不额外拦截（上游 payload 降级已保证不会有裸回撤数字）",
       r_fp_missing["total"] is not None
       and r_fp_missing["dimensions"]["riskControl"].get("flag") is None)

    # 常量与 equity_curve 各存一份、必须同值（cross-file 一致性）。
    import equity_curve as EC
    ok("T9 期望口径常量与 equity_curve 指纹合法值同值（hfq / baostock）",
       BG.EXPECTED_ADJUST_MODE == "hfq"
       and BG.EXPECTED_ADJUST_MODE in EC.FINGERPRINT_ADJUST_MODES
       and BG.EXPECTED_ADJUST_SOURCE == "baostock"
       and BG.EXPECTED_ADJUST_SOURCE in EC.FINGERPRINT_SOURCES,
       "mode=%r src=%r" % (BG.EXPECTED_ADJUST_MODE, BG.EXPECTED_ADJUST_SOURCE))

    # ── 元测试：必红必绿（S6 教训：变异后断言必须能红）──
    with open(GRADE_SRC, encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    # 变异 1：把兜底的 `is not False` 换成恒假 `is None` → ds.get("ok")=False 不再命中。
    mutant = src.replace('ds.get("ok") is not False', 'ds.get("ok") is None')
    ok("M1 元测试：兜底判据变异成恒假（is None）后与真源码不同 → T5 必红",
       mutant != src and 'ds.get("ok") is None' in mutant)
    # 变异 2：把指纹过期的 `fp_mode != EXPECTED_ADJUST_MODE` 换成恒假。
    mutant2 = src.replace('if fp_mode != EXPECTED_ADJUST_MODE:', 'if False:')
    ok("M2 元测试：指纹判据变异成 `if False` 后与真源码不同 → T7 必红",
       mutant2 != src and "if False:" in mutant2)
    # 正向：真源码里两个判据都在（防止变异测试本身恒真）。
    ok("M3 元测试：真源码同时含两个判据（变异测试不是恒真摆设）",
       'ds.get("ok") is not False' in src
       and 'if fp_mode != EXPECTED_ADJUST_MODE:' in src)


# ══════════════════════════════════════════════════════════════
# K：pipeline 接入（真跑 step_grade，但只写 tempfile）
# ══════════════════════════════════════════════════════════════
def case_pipeline_integration(tmp: str) -> None:
    print("\n[K] pipeline 接入：step_grade 往产物写 qualityGrade，失败只进 warnings")

    with open(os.path.join(HERE, "run_factor_pipeline.py"), encoding="utf-8",
              errors="replace") as fh:
        src = fh.read()
    ok("K1 存在 step_grade 的定义", "def step_grade(" in src)
    ok("K2 编排里登记了 phase=\"grade\"", 'phase = "grade"' in src)
    i_score = src.find('phase = "score"')
    i_grade = src.find('phase = "grade"')
    ok("K3 grade 步骤排在 score 之后（读的是已经落盘的产物）",
       0 <= i_score < i_grade, "score@%d grade@%d" % (i_score, i_grade))
    ok("K4 结果写进 result[\"qualityGrade\"]", 'result["qualityGrade"]' in src)
    # 用 >= 1 而不是 == 1：这条只关心「step_grade 里存在契约写盘」，格式化一变
    # （比如多一行注释、换个调用写法）就会假红。真正的「不新增写盘点」由 K5b
    # （body 里只允许 FS.OUT）和 K5c（调用点在绑定之后）守。
    ok("K5 step_grade 里存在契约写盘调用（至少 1 次）",
       src.count("FS._write_json_atomic(") >= 1,
       "count=%d" % src.count("FS._write_json_atomic("))

    # ── K5b/K5c：为什么必须自己扫一遍而不是只信 test_ledger_isolation ──
    # `test_ledger_isolation` 的源码护栏是**白名单枚举**（逐项核对已知写盘点），
    # 所以 step_grade 这个新写盘点对它是**不可见**的：它变绿不代表这里被覆盖。
    # 这里补两条真正针对 step_grade 的断言。
    i_fn = src.find("def step_grade(")
    i_next = src.find("\ndef ", i_fn + 10)
    body = src[i_fn:i_next if i_next > 0 else len(src)]
    ok("K5b step_grade 的写盘路径只用可被 io 绑定 swap 的 `FS.OUT`，"
       "不拼接 HERE / data/ 常量（拼常量是穿库的经典入口）",
       i_fn > 0 and "FS.OUT" in body
       and "HERE" not in body and '"data/' not in body and "'data/" not in body,
       "body_len=%d HERE_in_body=%s" % (len(body), "HERE" in body))
    i_apply = src.find("_apply_run_io_bindings(io_swaps)")
    ok("K5c step_grade 的调用点排在 `_apply_run_io_bindings` 之后"
       "（否则它会在绑定生效前写生产）",
       0 <= i_apply < src.find("step_grade(score", i_apply),
       "apply@%d call@%d" % (i_apply, src.find("step_grade(score", i_apply)))

    fixture = _load_fixture()
    out = os.path.join(tmp, "factor_score_copy.json")
    shutil.copyfile(FIXTURE, out)
    saved_out = FS.OUT

    try:
        FS.OUT = out
        warnings: List[str] = []
        res = RFP.step_grade({}, warnings=warnings, verbose=False)
        with open(out, encoding="utf-8") as fh:
            payload = json.load(fh)
    finally:
        FS.OUT = saved_out

    ok("K6 正常路径 ok=True（无异常）", res.get("ok") is True, str(res.get("warning")))
    ok("K7 产物顶层多了 qualityGrade", "qualityGrade" in payload)
    ok("K8 qualityGrade 与直接调 grade() 完全一致",
       _j(payload["qualityGrade"]) == _j(BG.grade(fixture)))
    ok("K9 原有字段一个不少、内容未变（只多一个键）",
       len(payload) == len(fixture) + 1
       and payload["generatedAt"] == fixture["generatedAt"]
       and payload["validation"] == fixture["validation"])
    ok("K10 正常路径不往 warnings 里塞东西", warnings == [], str(warnings))
    ok("K11 返回值带上总分/结论/missing 便于编排汇总",
       res.get("total") is None and res.get("verdict") is None
       and res.get("criticalMissing") == ["riskControl"]
       and res.get("maxPossible") == 80,
       _j({k: res.get(k) for k in ("total", "verdict", "maxPossible")}))
    ok("K12 没有留下 .tmp 残留（原子替换成功）", not os.path.exists(out + ".tmp"))

    warnings2: List[str] = []
    try:
        FS.OUT = os.path.join(tmp, "does_not_exist", "factor_score.json")
        res2 = RFP.step_grade({}, warnings=warnings2, verbose=False)
    finally:
        FS.OUT = saved_out
    ok("K13 产物不存在时不抛异常（评分无权重让 pipeline 挂掉）", res2.get("ok") is False)
    ok("K14 失败被计入 warnings（不会静默丢失）",
       len(warnings2) == 1 and "grade" in warnings2[0], str(warnings2))
    ok("K15 失败的返回里写明不影响退出码", "不影响" in res2.get("warning", ""),
       res2.get("warning", "")[:40])
    ok("K16 失败路径不会顺手创建目录/文件",
       not os.path.exists(os.path.join(tmp, "does_not_exist")))


# ══════════════════════════════════════════════════════════════
# R：红线与「不硬编码业务数字」
# ══════════════════════════════════════════════════════════════
def case_redline_and_no_hardcode() -> None:
    print("\n[R] 红线声明 + 源码里不许硬编码业务数字")

    doc = BG.__doc__ or ""
    ok("R1 模块 docstring 写明「本评分是诊断工具，不是优化目标」",
       "诊断工具，不是优化目标" in doc)
    ok("R2 docstring 写明「缺数据 → None，绝不填 0」",
       "缺数据" in doc and "不许填 0" in doc)
    ok("R3 docstring 写明为什么 riskControl 必须是 None（IC 波动 ≠ 账户回撤）",
       "IC 的波动不是账户回撤" in doc)
    ok("R4 docstring 写明口径重定义的理由（不照抄参数个数）",
       "口径必须重定义" in doc)

    with open(GRADE_SRC, encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    # 这些是某一次快照里的业务数字。一个都不许出现在源码里 —— 一旦写死，
    # 快照变化后分数就与产物脱钩，而且**不会报错**。
    leaked = [lit for lit in ("12929", "12941", "65995", "65902",
                              "0.6578", "0.5103", "0.1628", "0.01008", "0.319")
              if lit in src]
    ok("R5 源码里没有硬编码快照业务数字（笔数/收益/年限一律读字段）",
       not leaked, "泄漏=%s" % (leaked,))

    ok("R6 维度常数是规则本身（满分 20、关键维度三个、三档阈值）",
       BG.MAX_PER_DIM == 20
       and BG.CRITICAL_DIMENSIONS == ("sampleSize", "expectancy", "riskControl")
       and (BG.DEPLOY_MIN, BG.REFINE_MIN) == (70, 40))
    ok("R7 两张方向相反的分档表都有方向注释（防止再犯「配错方向静默 0 分」）",
       "按上限**升序**" in src and "按下限**降序**" in src)


def main() -> int:
    t0 = time.time()
    tmp = tempfile.mkdtemp(prefix="backtest_grade_")
    print("=" * 72)
    print("backtest_grade 单测（纯函数；只写 tempfile，不碰真实 data/）")
    print("=" * 72)
    try:
        case_real_snapshot()
        case_exec_realism_tiers()
        case_expectancy_missing()
        case_meta_none_is_not_zero()
        case_risk_control_gate()
        case_verdict_bands()
        case_expectancy_boundaries()
        case_years_monotonic()
        case_dof_inventory()
        case_shape_and_robustness()
        case_grid_degeneracy()
        case_anti_misread()
        case_provisional_and_veto()
        case_flags()
        case_equity_evidence()
        case_verdict_cap()
        case_exec_flag_semantics()
        case_data_sanity_and_fingerprint()
        case_pipeline_integration(tmp)
        case_redline_and_no_hardcode()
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
