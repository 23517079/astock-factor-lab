# -*- coding: utf-8 -*-
"""test_prod_rebind_targets — 生产重建入口"写盘目标绑定"门禁（方案 R4 §1.5，R2 致命漏洞 1）。

背景（11-19 同款病根）
----------------------
阶段 A 要写影子表 `stock_daily_raw_new` / `stock_daily_adj`，旧 `stock_daily`
（qfq 留证）要求"一个字节不动"。若写盘函数把目标写死成模块级 `TABLE_RAW`，
就会把 raw 数据灌进旧 qfq 表、覆盖留证 —— 与 2026-11-19"只改 db 形参、其余
写盘点仍绑生产模块常量"是同一个病根。

本门禁照搬 `test_table_switch_gate.scan_one` 的 AST 级检测（只看非 docstring 的
`ast.Constant(str)`，且字符串里同时含【写盘 SQL 关键词】与【裸 stock_daily token】），
对 `prod_rebuild.py` 断言：

  * 必绿：所有写盘目标都是 %s 注入参数（写盘函数体内无模块级表名常量）；
  * 必红：任何写盘 SQL 里出现裸 `stock_daily`（无 _raw_new/_adj/_legacy_qfq 后缀）；
  * M1/M2 双向元测试：注入一处裸表名必红、改回注入参数必绿 —— 防止恒红/恒绿假门禁。

不进常规必绿套件以外的特殊模式；当前真源码应为 GREEN（与切表门禁当前 RED 相反）。

用法：python tests/test_prod_rebind_targets.py
"""
from __future__ import annotations

import ast
import os
import re
import sys
from typing import Any, Dict, List, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TARGET = os.path.join(ROOT, "prod_rebuild.py")

# 裸 stock_daily：前后不能是 \w，故 stock_daily_adj / stock_daily_raw_new /
# stock_daily_legacy_qfq（后跟 _）都不命中。
_BARE_TABLE_RE = re.compile(r"(?<![\w])stock_daily(?![\w])", re.IGNORECASE)
# 写盘动作关键词：只认真正落盘的动作，不含 SELECT/FROM（读旧表在本入口是合法的）。
_WRITE_SQL_RE = re.compile(
    r"\b(INSERT|CREATE|ALTER|DROP|REPLACE|UPDATE|DELETE|INTO)\b", re.IGNORECASE)

# 写盘函数体内禁止出现的模块级表名常量（必须靠参数注入）。
TABLE_CONSTANTS = {"TABLE_LIVE", "TABLE_RAW_NEW", "TABLE_ADJ",
                   "TABLE_LEGACY", "PROD_DB"}
# 阶段 A 数据写盘函数：方案 §1.5 要求函数体内【无模块级表名常量】，目标全靠参数注入。
DATA_WRITE_FUNCS = ("create_shadow_table", "write_pair_to", "symbol_is_complete")
# 阶段 B schema 改名函数：方案 §1.5 允许"改名 SQL 目标用常量集中定义、集中审计"，
# 但仍须通过 live/raw_new/legacy 参数注入（支持哨兵演练换名），不得在 SQL 串写死裸表。
RENAME_FUNCS = ("phase_b_switch", "rollback_switch")

_PASS = 0
_FAIL = 0


def ok(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print("  ✓ %s%s" % (name, ("  — " + detail) if detail else ""))
    else:
        _FAIL += 1
        print("  ✗ %s%s" % (name, ("  — " + detail) if detail else ""))


def _read_src() -> str:
    with open(TARGET, encoding="utf-8") as fh:
        return fh.read()


def _docstring_lines(tree: ast.AST) -> set:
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
    best = "<module>"
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= lineno <= getattr(node, "end_lineno", node.lineno):
                best = node.name
    return best


def scan_write_targets(src: str) -> List[Dict[str, Any]]:
    """扫源码，返回所有【写盘 SQL 里写死裸 stock_daily】的违规点。"""
    tree = ast.parse(src)
    doc_lines = _docstring_lines(tree)
    findings: List[Dict[str, Any]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if node.lineno in doc_lines:
            continue
        text = node.value
        if not _WRITE_SQL_RE.search(text):
            continue
        if not _BARE_TABLE_RE.search(text):
            continue
        findings.append({"line": node.lineno,
                         "func": _enclosing_function(tree, node.lineno),
                         "sql": text.strip()[:80]})
    findings.sort(key=lambda f: f["line"])
    return findings


def func_uses_table_const(src: str, func_name: str) -> List[str]:
    """返回函数在【函数体内】引用的模块级表名常量（应为空）。"""
    tree = ast.parse(src)
    hits: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) \
                        and sub.id in TABLE_CONSTANTS:
                    hits.append(sub.id)
    return sorted(set(hits))


def case_real_source() -> Tuple[str, List[Dict[str, Any]]]:
    print("\n[R] 真源码扫描")
    src = _read_src()
    ok("R0 prod_rebuild.py 存在且可 AST parse", bool(src.strip()))
    findings = scan_write_targets(src)
    ok("R1 真源码写盘 SQL 无裸 stock_daily（写盘目标全注入）→ GREEN",
       len(findings) == 0,
       "违规=%d %s" % (len(findings),
                      [f["func"] + ":" + str(f["line"]) for f in findings][:6]))
    return src, findings


def case_injection_parameterized(src: str) -> None:
    print("\n[I] 写盘目标参数化 / 无模块级表名常量 / turnover / 纯函数复用")
    # 阶段 A 数据写盘函数体内都不引用 TABLE_* / PROD_DB 常量（目标靠参数注入）
    for fn in DATA_WRITE_FUNCS:
        hits = func_uses_table_const(src, fn)
        ok("I-write %s 函数体无模块级表名常量" % fn, len(hits) == 0, "命中=%s" % hits)
    # 阶段 B 改名函数：目标通过 live/raw_new/legacy 参数注入（哨兵演练可换名），
    # 默认参数用模块集中常量是 §1.5 允许的"集中定义"；SQL 串本身是 %s 占位。
    tree_b = ast.parse(src)
    for fn in RENAME_FUNCS:
        params = set()
        for node in ast.walk(tree_b):
            if isinstance(node, ast.FunctionDef) and node.name == fn:
                params = {a.arg for a in node.args.kwonlyargs}
                params |= {a.arg for a in node.args.args}
        ok("I-rename %s 目标表靠 live/raw_new/legacy 参数注入" % fn,
           {"live", "raw_new", "legacy"}.issubset(params), "参数=%s" % sorted(params))
    # 写盘 SQL 用 %s 注入（AST：含 INSERT/CREATE/ALTER 且含 '%s' 的 Constant）
    tree = ast.parse(src)
    inject_sql = [n.value for n in ast.walk(tree)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)
                  and _WRITE_SQL_RE.search(n.value) and "%s" in n.value]
    ok("I1 写盘 SQL 走 %s 注入参数（含 INSERT/CREATE/ALTER 的占位符串）",
       len(inject_sql) >= 3, "注入 SQL 串数=%d" % len(inject_sql))
    # 金额列名 turnover（不得在 DDL/INSERT 里写 amount 列）
    ddl_insert = [n.value for n in ast.walk(tree)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str)
                  and (_WRITE_SQL_RE.search(n.value))]
    joined = " ".join(ddl_insert)
    ok("I2 写盘列名为 turnover（生产/计算路径口径）", "turnover" in joined)
    ok("I3 写盘 SQL 未把金额列写成 amount", ",amount)" not in joined
       and ",amount," not in joined and "amount REAL" not in joined)
    # 只复用纯函数
    ok("I4 只 import fetch_pair / audit_multiplicative 两个纯函数",
       "from rebuild_daily import fetch_pair, audit_multiplicative" in src)
    forbidden = ("write_pair", "create_tables", "assert_isolated_db",
                 "DDL_RAW", "DDL_ADJ", "rename_legacy_sql")
    # 排除 docstring 里的说明文字：只看 import 语句
    imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    import_src = "\n".join(ast.unparse(n) for n in imports)
    leaked = [f for f in forbidden if re.search(r"\b%s\b" % f, import_src)]
    ok("I5 不 import rebuild_daily 的任何写盘/守卫函数", len(leaked) == 0,
       "泄漏=%s" % leaked)
    # 四把锁 + 审计 START + __WRITE_PROD__
    ok("I6 --i-know-prod / SEQUOIA_PROD_REBUILD / confirm_prod_write 齐备",
       all(x in src for x in ("--i-know-prod", "SEQUOIA_PROD_REBUILD", "confirm_prod_write")))
    ok("I7 START 在任何写盘前（check_four_locks 位于 ledger.start() 之前）",
       src.index("check_four_locks(args, paths)") < src.index("ledger.start()"))
    ok("I8 顶部 __WRITE_PROD__ 显式声明", "__WRITE_PROD__" in src
       and src.index("__WRITE_PROD__") < src.index("def main"))


def case_meta_tests(src: str) -> None:
    print("\n[M] 必红必绿元测试（同一套 scan，内存副本，不改生产源码）")
    # 真源码 GREEN
    green = scan_write_targets(src)
    ok("M0 真源码 GREEN（违规=0）", len(green) == 0)

    # M1：把 write_pair_to 的真实 INSERT SQL 里 %s 注入参数换成裸 stock_daily → 必红。
    needle = "INTO %s(symbol,date,open"
    injected = src.replace(needle, "INTO stock_daily(symbol,date,open", 1)
    red = scan_write_targets(injected)
    hit_write = any(f["func"] == "write_pair_to" for f in red)
    ok("M1 元测试：写盘 SQL %s→裸 stock_daily → RED（且定位 write_pair_to）",
       injected != src and len(red) > 0 and hit_write,
       "违规=%d 命中write_pair_to=%s" % (len(red), hit_write))

    # M2：把阶段 B 的 ALTER %s 也注入裸表 → 必红；再改回注入参数 → 回到 GREEN。
    needle_b = "ALTER TABLE %s RENAME TO %s"
    injected_b = src.replace(needle_b, "ALTER TABLE stock_daily RENAME TO %s", 1)
    red_b = scan_write_targets(injected_b)
    ok("M2a 阶段 B ALTER 注入裸 stock_daily → RED",
       injected_b != src and len(red_b) > 0, "违规=%d" % len(red_b))
    restored = injected_b.replace("ALTER TABLE stock_daily RENAME TO %s", needle_b, 1)
    green_b = scan_write_targets(restored)
    ok("M2b 改回 %s 注入参数 → GREEN（证明 M1/M2a 的红来自变异本身）",
       restored == src and len(green_b) == 0, "违规=%d" % len(green_b))

    # M3：换影表名（stock_daily_adj）不算裸表 → 仍 GREEN（后缀免疫）
    shadow = src.replace(needle, "INTO stock_daily_adj(symbol,date,open", 1)
    ok("M3 元测试：换成影表名 stock_daily_adj 不判红（后缀免疫）",
       len(scan_write_targets(shadow)) == 0)


def main() -> int:
    print("=" * 64)
    print("prod_rebind_targets — 写盘目标绑定 AST 门禁")
    print("目标：%s" % TARGET)
    print("=" * 64)
    src, _findings = case_real_source()
    case_injection_parameterized(src)
    case_meta_tests(src)
    print("\n" + "=" * 64)
    print("RESULT: pass=%d fail=%d" % (_PASS, _FAIL))
    print("=" * 64)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
