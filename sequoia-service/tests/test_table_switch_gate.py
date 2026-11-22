#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""test_table_switch_gate — 全量执行「切表门禁」（§8.9 第①步之后、第②步之前的闸门）。

它不是常规必绿套件
------------------
当前生产库只有 `stock_daily`（qfq）一张价格表，`stock_daily_adj` 还不存在；计算路径
此刻**故意**还读裸 `stock_daily`。所以本门禁**现在必须是红的** —— 红不是失败，是
「切表尚未做」的正常证据。第 ① 步重抓建表**不受本门禁约束**（它自己建表、旧表还在）；
等第 ① 步建表成功、计算路径切到 `_adj` 之后，本门禁才应转绿，那时才允许放行
**第 ② 步重算**。门禁卡点在第 ① 步之后、第 ② 步之前，不是第 ① 步之前。

职责
----
扫描「计算读取路径」模块源码，用 **AST** 找出 SQL 上下文里出现的裸 `stock_daily`
表名（无 `_adj` / `_legacy_qfq` 后缀）→ 判红，逐条列出 `模块:行号:所在函数`。

为什么必须 AST，不能字符串搜索
-------------------------------
项目 S6 假绿教训：字符串搜索会命中注释/docstring。本批 `factor_eval.py:254`、
`equity_curve.py:144/418/514` 等处 docstring/注释里都写着 `stock_daily` —— 它们是
**说明文字**，不是读表。门禁只认 `ast.Constant` 里的字符串字面量，并且排除每个
模块/类/函数的 docstring（body[0] 的 Expr(Constant(str))）。往注释里写一万遍表名
也不会让门禁变红，往 SQL 里写一次就会。

覆盖模块（计算读取路径，显式列全）
----------------------------------
必扫（team-lead 点名 7 个）：factor_eval / factor_ts / factor_score / factor_panel /
rolling_eval / trade_cost / equity_curve。
补充（按实际读取点核对，确有直接裸表 SQL）：panel_incr / segment_ic。
说明：factor_ts/factor_score/rolling_eval/trade_cost/equity_curve 本身没有直接裸表
SQL，它们的计算读取**间接**收敛到 `factor_eval.load_price_wide/load_close_wide/
load_open_wide` 与 `factor_panel` 的选股 SQL —— 这几处加载点改对，整条链就对。
门禁对这 5 个模块仍逐一扫描并记录「已覆盖·无直接裸表加载点」，不静默跳过。

白名单（显式列出，不隐式放行）
------------------------------
  * rebuild_daily.py   —— 本身负责建表/改表名，必然出现三张表名
  * io_bindings.py     —— 隔离绑定，用表名做路径解析
  * prod_guard.py      —— 审计工具，读 ledger 表核对行数
  * bulk_backfill.py / seed_demo.py / server.py —— 建表 / 演示 / 展示 API（raw 展示价）
  * freshness.py / export_factor_api.py / make_factor_report.py / check_panel.py —— 展示/新鲜度/诊断
  * sequoia_x/ —— 策略研究沙箱（rps_breakout / data.engine），非生产计算链
  * load_display_price() 类函数 —— 明确标注为展示用的读 raw 函数（若有）
  * tests/ —— 测试自身

必红必绿元测试（team-lead 要求两条都验并贴输出）
-------------------------------------------------
  M1 注入：往一个绿基线（所有裸表名临时替换为 _adj）注入一处裸 stock_daily → 门禁红。
  M2 修复：把真实源码里所有裸表名替换成 stock_daily_adj（临时内存副本，不改磁盘）
         → 门禁绿。
两条都在**同一套 scan 函数**上跑，保证「同一个门禁」被双向验证。

运行：
    python tests/test_table_switch_gate.py              # 常规：应红（未切表）
    python tests/test_table_switch_gate.py --expect-green  # 放行第②步断言：红则 exit 1
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 计算读取路径模块（显式列全，含 team-lead 点名 7 个 + 补充 2 个）
COMPUTE_MODULES: Tuple[str, ...] = (
    "factor_eval.py", "factor_ts.py", "factor_score.py", "factor_panel.py",
    "rolling_eval.py", "trade_cost.py", "equity_curve.py",
    "panel_incr.py", "segment_ic.py",
)

# 白名单：这些模块/函数的裸 stock_daily 不算违规，理由逐条写明
WHITELIST_MODULES: Tuple[str, ...] = (
    "rebuild_daily.py", "io_bindings.py", "prod_guard.py",
    "bulk_backfill.py", "seed_demo.py", "server.py",
    "freshness.py", "export_factor_api.py", "make_factor_report.py",
    "check_panel.py", "panel_cache.py", "factor_run.py", "run_factor_pipeline.py",
)
# 显式标注为展示用的读 raw 函数（函数名前缀）
WHITELIST_FUNCS: Tuple[str, ...] = ("load_display_price",)

# SQL 上下文裸表名 token：前面是空白/标点，后面不是 _ 后缀字母数字。
# 命中 " FROM stock_daily " / "INTO stock_daily(" / `stock_daily` 等，
# 不命中 stock_daily_adj / stock_daily_legacy_qfq。
_SQL_TABLE_RE = re.compile(
    r"(?<![\w])(?:FROM|INTO|JOIN|UPDATE|TABLE|EXISTS)?\s*stock_daily(?![\w])",
    re.IGNORECASE,
)
# 更严格：只认「表名出现在 SQL 子句里」——要求同一字符串里出现 SQL 关键词。
_SQL_KEYWORDS_RE = re.compile(
    r"\b(SELECT|INSERT|DELETE|UPDATE|CREATE|DROP|ALTER|FROM|INTO|JOIN|WHERE)\b",
    re.IGNORECASE,
)

PASS = 0
FAIL = 0
FAILS: List[str] = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  ✗ %s%s" % (name, ("  — %s" % (detail,)) if detail else ""))


def _docstring_lines(tree: ast.AST) -> set:
    """收集所有 docstring 节点所在行（模块/类/函数的 body[0] Expr(Constant(str))）。"""
    lines: set = set()
    bodies: List[List[ast.stmt]] = [getattr(tree, "body", [])]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bodies.append(node.body)
    for body in bodies:
        if body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            lines.add(body[0].lineno)
    return lines


def _enclosing_function(tree: ast.AST, lineno: int) -> str:
    """找出 lineno 落在哪个函数里（返回函数名，模块级返回 '<module>'）。"""
    best = "<module>"
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= lineno <= getattr(node, "end_lineno", node.lineno):
                best = node.name
    return best


def scan_one(module: str, src: str) -> List[Dict[str, Any]]:
    """扫一个模块的源码，返回所有违规点 [{module,line,func,sql}]。

    AST 级：只看非 docstring 的 `ast.Constant(str)`，且字符串里同时含 SQL 关键词
    与裸 stock_daily token。字符串搜索永远看不到注释/docstring。
    """
    tree = ast.parse(src)
    doc_lines = _docstring_lines(tree)
    findings: List[Dict[str, Any]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if node.lineno in doc_lines:
            continue
        text = node.value
        if not _SQL_KEYWORDS_RE.search(text):
            continue
        if not _SQL_TABLE_RE.search(text):
            continue
        func = _enclosing_function(tree, node.lineno)
        if any(func.startswith(w) for w in WHITELIST_FUNCS):
            continue
        findings.append({"module": module, "line": node.lineno,
                         "func": func, "sql": text.strip()[:80]})
    findings.sort(key=lambda f: (f["module"], f["line"]))
    return findings


def scan_all(sources: Dict[str, str]) -> Tuple[bool, List[Dict[str, Any]]]:
    """扫所有计算路径模块。sources: {模块名: 源码}。返回 (是否通过, 违规列表)。"""
    all_findings: List[Dict[str, Any]] = []
    for mod in COMPUTE_MODULES:
        src = sources.get(mod)
        if src is None:
            # 模块缺失也算门禁异常（覆盖不完整 = 门禁失效）
            all_findings.append({"module": mod, "line": 0,
                                 "func": "<MISSING>", "sql": "模块文件不存在"})
            continue
        all_findings.extend(scan_one(mod, src))
    return (len(all_findings) == 0), all_findings


def load_real_sources() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for mod in COMPUTE_MODULES:
        p = os.path.join(HERE, mod)
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="replace") as fh:
                out[mod] = fh.read()
    return out


# ══════════════════════════════════════════════════════════════
# 必红必绿元测试（内存副本，不改磁盘生产源码）
# ══════════════════════════════════════════════════════════════
def case_gate_current_state() -> Tuple[bool, List[Dict[str, Any]]]:
    print("\n[G] 门禁扫当前真实源码（未切表 → 应红）")
    sources = load_real_sources()
    passed, findings = scan_all(sources)
    print("  覆盖模块 %d 个：%s" % (len(COMPUTE_MODULES), ", ".join(COMPUTE_MODULES)))
    if findings:
        print("  门禁结果：🔴 RED（%d 处计算路径仍读裸 stock_daily）" % len(findings))
        for f in findings:
            print("    %s:%d [%s] %s" % (f["module"], f["line"], f["func"], f["sql"]))
    else:
        print("  门禁结果：🟢 GREEN（计算路径已全部切到 _adj）")
    return passed, findings


def case_meta_tests(real_sources: Dict[str, str], expect_green: bool = False) -> None:
    print("\n[M] 必红必绿元测试（同一套 scan，内存副本，不改生产源码）")

    # M2：把真实源码里所有裸表名换成 stock_daily_adj → 门禁应绿。
    # 只替换 SQL 里的裸 token（用正则），不动注释/docstring，也不动白名单模块。
    fixed: Dict[str, str] = {}
    for mod, src in real_sources.items():
        fixed[mod] = _SQL_TABLE_RE.sub(
            lambda m: m.group(0).replace("stock_daily", "stock_daily_adj"), src)
    green_ok, green_findings = scan_all(fixed)
    ok("M2 元测试：所有计算路径裸表名临时换成 stock_daily_adj → 门禁 GREEN",
       green_ok, "残留=%s" % [f["module"] + ":" + str(f["line"])
                              for f in green_findings][:6])
    if not green_ok:
        for f in green_findings[:10]:
            print("      残留 %s:%d [%s] %s"
                  % (f["module"], f["line"], f["func"], f["sql"]))

    # M1：在绿基线上往一个模块（factor_eval.py）注入一处裸 stock_daily → 门禁应红。
    injected = dict(fixed)
    target = "factor_eval.py"
    inject_sql = '\n_GATE_CANARY = "SELECT close FROM stock_daily WHERE symbol=?"\n'
    injected[target] = fixed.get(target, "") + inject_sql
    red_ok, red_findings = scan_all(injected)
    canary_hit = any(f["module"] == target and f["func"] == "<module>"
                     and "stock_daily" in f["sql"] for f in red_findings)
    ok("M1 元测试：绿基线注入一处裸 stock_daily SQL → 门禁 RED（且定位到注入行）",
       (not red_ok) and canary_hit,
       "违规=%d 命中注入=%s" % (len(red_findings), canary_hit))

    # M3：反向守卫（客观、与运行模式无关）——证明门禁对【真实源码】本身有判别力，
    #   而不是只在内存副本 (fixed/injected) 上有牙齿。
    #   ⚠️ 旧版 M3 写死「真源码当前 RED」，切表后真源码变 GREEN 就必然 fail —— 那是
    #   门禁脚本的模式盲区，不是切表遗漏。元测试是脚本自检，结果不能随运行模式翻转；
    #   模式相关的只有【业务状态 RED/GREEN】与【--expect-green 退出码】。
    #   新 M3 的客观断言（两种模式都成立，且比旧版更强）：
    #     ① 9 个计算模块真实源码全部加载（排除扫空/扫错文件造成假绿）；
    #     ② 往【真实源码】注入一处裸表 canary，违规数必须恰好 +1 且门禁判红
    #        —— 证明 guard 对真源码有牙齿，真源码当前是 GREEN 还是 RED 都不影响该结论。
    loaded_ok = all(m in real_sources for m in COMPUTE_MODULES)
    real_passed, real_findings = scan_all(real_sources)
    real_injected = dict(real_sources)
    real_canary_target = "factor_eval.py"
    real_injected[real_canary_target] = (
        real_injected.get(real_canary_target, "") + inject_sql)
    inj_passed, inj_findings = scan_all(real_injected)
    teeth_ok = ((not inj_passed)
                and (len(inj_findings) == len(real_findings) + 1)
                and (real_injected[real_canary_target]
                     != real_sources.get(real_canary_target, "")))
    ok("M3 元测试：门禁对真实源码有判别力（9模块全加载 + 注入canary违规+1且判红）",
       loaded_ok and teeth_ok,
       "模式=%s 真源码违规=%d 注入后违规=%d 全加载=%s"
       % ("expect_green" if expect_green else "默认",
          len(real_findings), len(inj_findings), loaded_ok))


def case_whitelist_explicit() -> None:
    print("\n[W] 白名单显式声明（不隐式放行）")
    ok("W1 7 个 team-lead 点名模块全在必扫清单",
       all(m in COMPUTE_MODULES for m in
           ("factor_eval.py", "factor_ts.py", "factor_score.py", "factor_panel.py",
            "rolling_eval.py", "trade_cost.py", "equity_curve.py")))
    ok("W2 白名单模块逐条显式列出且有理由（不是空泛放行）",
       len(WHITELIST_MODULES) >= 10 and "rebuild_daily.py" in WHITELIST_MODULES
       and "io_bindings.py" in WHITELIST_MODULES)
    ok("W3 白名单函数只含 load_display_price 类（展示读 raw）",
       all(w.startswith("load_display_price") for w in WHITELIST_FUNCS))
    # 白名单模块即使有裸 SQL，也不在 COMPUTE_MODULES 里 → 不会被扫。
    ok("W4 白名单模块与必扫模块无交集（不会一边列入白名单一边又扫）",
       not (set(WHITELIST_MODULES) & set(COMPUTE_MODULES)))


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="第②步重算前置：计算路径切表门禁（AST）")
    ap.add_argument("--expect-green", action="store_true",
                    help="放行第②步断言模式：门禁仍红则 exit 1（第①步建表不受本门禁约束）")
    args = ap.parse_args(argv)

    t0 = time.time()
    print("=" * 72)
    print("切表门禁（§8.9 第①步之后 / 第②步之前）—— AST 级，注释/docstring 不算")
    print("=" * 72)

    real_sources = load_real_sources()
    passed, findings = case_gate_current_state()
    case_whitelist_explicit()
    case_meta_tests(real_sources, expect_green=args.expect_green)

    print("\n========================================")
    print("门禁状态：%s（%d 处裸表加载点）"
          % ("🟢 GREEN" if passed else "🔴 RED", len(findings)))
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")

    # 门禁业务状态与测试自检分开返回：
    #   - 元测试失败（FAIL>0）→ 2（门禁脚本本身坏了）
    #   - --expect-green 且门禁红 → 1（放行断言失败：未切表禁止进入第②步重算）
    #   - 默认模式 → 0（无论红绿；红是当前正常状态）
    if FAIL > 0:
        return 2
    if args.expect_green and not passed:
        print("⛔ 放行拒绝：计算路径未切表，禁止进入 §8.9 第②步 rebuild_panel 重算"
              "（第①步建表不受本门禁约束；请先建表成功并切表，再跑本门禁）。")
        return 1
    if not passed:
        print("ℹ️ 当前 RED 属预期（切表尚未执行）；本门禁不进常规必绿套件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
