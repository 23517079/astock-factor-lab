#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_rebuild_panel_indexes.py — rebuild_panel 替换段索引规范化的必红必绿元测试。

根因（task #97）
---------------
SQLite 索引名**库级全局**，`ALTER TABLE factor_panel_new RENAME TO factor_panel`
**不改索引名**。旧实现只重建 idx_factor_date，留下带 _new 后缀的两个索引：
下一轮重建时旧表占着 ux_factor_panel_new，`CREATE UNIQUE INDEX IF NOT EXISTS
ux_factor_panel_new` 静默 no-op，DROP 旧表时把唯一索引一起删掉 —— 每轮重建
都复发「唯一约束丢失」。修法：替换后 DROP 所有遗留名、按规范名重建三个，
并 fail-closed 校验（缺一即 return 1、不登记 rebuildId）。

本测试用 **AST 读真实源码**，在内存库上跑真实函数，不用字符串搜索（S6 教训）：
- G1/G2  真源码判绿：AST 提取 CANONICAL_INDEXES 三元组 = 期望；真实函数重建后签名齐全。
- M1/M2/M3 必红：注入「漏建 ux」「残留 _new 名」「列序错」三种变体，判据必须判红。
- F1     fail-closed 落点：AST 确认索引校验在 write_rebuild_info 之前、且 return 1。

用法: python -B tests/test_rebuild_panel_indexes.py
"""
from __future__ import annotations

import ast
import os
import sqlite3
import sys
from typing import Dict, List, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import rebuild_panel as RP  # noqa: E402

PASS = 0
FAIL = 0


def ok(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s%s" % (name, ("  — " + detail) if detail else ""))
    else:
        FAIL += 1
        print("  ✗ %s%s" % (name, ("  — " + detail) if detail else ""))


SRC = os.path.join(ROOT, "rebuild_panel.py")
SOURCE = open(SRC, encoding="utf-8").read()
TREE = ast.parse(SOURCE)

# 期望的三索引规范（独立于被测源码写死，避免「源码改成什么就期望什么」的假绿）
EXPECTED = (
    ("ux_factor_panel", 1, ("date", "symbol", "factor")),
    ("ix_factor_panel", 0, ("factor", "date")),
    ("idx_factor_date", 0, ("factor", "date")),
)


def _module_assign(tree: ast.Module, name: str):
    """取模块级赋值节点（AST 级，不读字符串）。"""
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node
    return None


def _literal_tuple(node: ast.AST):
    """把 ast.Tuple(元素为 Tuple) 还原成 Python 元组元组；失败返回 None。"""
    try:
        val = ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return None
    return val


# ══════════════════════════════════════════════════════════════
# G：真源码判绿
# ══════════════════════════════════════════════════════════════
def case_green() -> None:
    print("\n[G] 真源码判绿（AST 提取常量 + 真实函数重建）")

    assign = _module_assign(TREE, "CANONICAL_INDEXES")
    ok("G1 CANONICAL_INDEXES 在源码中是模块级常量（AST 可见）",
       assign is not None)
    got = _literal_tuple(assign.value) if assign is not None else None
    ok("G2 三个规范索引名 / unique / 列序逐项正确",
       got == EXPECTED, "源码=%s" % (got,))

    # 真实函数：内存库建表 → RENAME 场景 → 重建索引 → 签名齐全
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE factor_panel (date TEXT, symbol TEXT, factor TEXT, value REAL)")
    # 模拟上一轮遗留的 _new 索引占名（复发根因场景）
    conn.execute("CREATE UNIQUE INDEX ux_factor_panel_new ON factor_panel(date, symbol, factor)")
    conn.execute("CREATE INDEX ix_factor_panel_new ON factor_panel(factor, date)")
    conn.execute("CREATE INDEX idx_factor_date ON factor_panel(factor, date)")
    RP.rebuild_canonical_indexes(conn)
    sig = RP.index_signature(conn)
    ok("G3 真实函数重建后：_new 遗留名被清掉、三个规范名齐全",
       RP.indexes_satisfy(sig), "签名=%s" % sorted(sig))
    ok("G4 重建结果恰为三个规范索引（无多余）",
       len(sig) == 3 and all(n.endswith("_new") is False for n, _u, _c in sig),
       "%d 个" % len(sig))
    conn.close()


# ══════════════════════════════════════════════════════════════
# M：必红 —— 注入三种变体，判据必须判红
# ══════════════════════════════════════════════════════════════
def _db_with(names: List[Tuple[str, int, Tuple[str, ...]]]) -> set:
    """按给定 (name, unique, cols) 建内存库，返回真实 index_signature。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE factor_panel (date TEXT, symbol TEXT, factor TEXT, value REAL)")
    for name, unique, cols in names:
        kind = "UNIQUE INDEX" if unique else "INDEX"
        conn.execute("CREATE %s %s ON factor_panel(%s)" % (kind, name, ", ".join(cols)))
    sig = RP.index_signature(conn)
    conn.close()
    return sig


def case_meta_red() -> None:
    print("\n[M] 必红：注入漏建 / 残留 _new / 列序错三种变体")

    # M1 故意漏建 ux（唯一键）—— 这正是旧实现退化的形态
    omit_ux = [x for x in EXPECTED if x[0] != "ux_factor_panel"]
    sig_m1 = _db_with(omit_ux)
    ok("M1 漏建 ux_factor_panel → indexes_satisfy 判红",
       RP.indexes_satisfy(sig_m1) is False, "签名=%s" % sorted(sig_m1))

    # M2 三个规范索引齐全，但残留一个 _new 名（复发隐患）
    with_legacy = list(EXPECTED) + [("ux_factor_panel_new", 1, ("date", "symbol", "factor"))]
    sig_m2 = _db_with(with_legacy)
    ok("M2 残留 _new 名 → indexes_satisfy 判红",
       RP.indexes_satisfy(sig_m2) is False, "签名=%s" % sorted(sig_m2))

    # M3 ux 列序错（symbol 与 factor 颠倒）—— 唯一键语义变了
    bad_order = [
        ("ux_factor_panel", 1, ("date", "factor", "symbol")),
        ("ix_factor_panel", 0, ("factor", "date")),
        ("idx_factor_date", 0, ("factor", "date")),
    ]
    sig_m3 = _db_with(bad_order)
    ok("M3 ux 列序颠倒 → indexes_satisfy 判红",
       RP.indexes_satisfy(sig_m3) is False, "签名=%s" % sorted(sig_m3))


# ══════════════════════════════════════════════════════════════
# F：fail-closed 落点（AST 级，确保校验真的挡在登记 rebuildId 之前）
# ══════════════════════════════════════════════════════════════
def case_failclosed_wiring() -> None:
    print("\n[F] fail-closed 落点（AST：索引校验在登记 rebuildId 之前）")

    main_fn = next((n for n in TREE.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main"), None)
    ok("F1 main() 存在（AST 可见）", main_fn is not None)
    if main_fn is None:
        return

    # 找写入 rebuildId 的调用行 & 索引校验行，比较 lineno
    write_line = None
    check_line = None
    rebuild_call_line = None
    for node in ast.walk(main_fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fn = node.func.id
            if fn == "write_rebuild_info" and write_line is None:
                write_line = node.lineno
            if fn == "indexes_satisfy" and check_line is None:
                check_line = node.lineno
            if fn == "rebuild_canonical_indexes" and rebuild_call_line is None:
                rebuild_call_line = node.lineno

    ok("F2 替换段调用了 rebuild_canonical_indexes", rebuild_call_line is not None,
       "L%s" % rebuild_call_line)
    ok("F3 索引校验调用在 write_rebuild_info 之前（fail-closed 落点正确）",
       check_line is not None and write_line is not None and check_line < write_line,
       "check=L%s write=L%s" % (check_line, write_line))

    # 确认校验未过时 return 1（在同一函数里存在 return 1 且大于 check_line）
    returns_1 = [n.lineno for n in ast.walk(main_fn)
                 if isinstance(n, ast.Return) and isinstance(n.value, ast.Constant)
                 and n.value.value == 1]
    ok("F4 校验失败分支存在 return 1（非零退出、不登记）",
       any(r > check_line for r in returns_1) if check_line else False,
       "return1 行=%s" % returns_1)


def main() -> int:
    print("rebuild_panel 索引规范化元测试（必红必绿，AST + 真实函数）")
    case_green()
    case_meta_red()
    case_failclosed_wiring()
    print("\n" + "=" * 48)
    print("RESULT: pass=%d fail=%d" % (PASS, FAIL))
    print("=" * 48)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
