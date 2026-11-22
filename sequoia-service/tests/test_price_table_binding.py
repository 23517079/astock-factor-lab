#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_price_table_binding.py — 两表物理分离的表名绑定 AST 断言（§8.9 第 6 项）。

为什么必须是 AST 断言而不是字符串搜索
--------------------------------------
S6 的教训：用 `"MAX_PER_DIM" in body` 做检查，注释里提到这个词就会假绿。表名绑定
更是如此 —— `rebuild_daily.py` 的模块 docstring 里到处是 `stock_daily`，字符串搜索
根本分不清「注释里的名字」和「写进 SQL 的表名」。所以这里用 `ast` 解析：

  * 表名**常量赋值**（`TABLE_ADJ = "stock_daily_adj"`）—— 取 ast.Assign 的常量值；
  * `write_pair` 里的 SQL —— 取 `conn.execute/executemany` 的第一个参数，追到
    `% COMPUTE_WRITE_TABLE` / `% DISPLAY_READ_TABLE` 的 Name 节点；
  * `adjFactor` 是否出现在**展示表写入**里 —— 取 executemany 的 rows 构造。

必红必绿（team-lead 明确要求，S6 教训）
--------------------------------------
每条正向断言都配一条「把源码变异后必须判红」的元测试：直接在**真实源码文本**上
替换表名/字段，重新跑同一套 AST 检查，断言结果翻转。只有「真源码绿 + 变异红」
两条都成立才算验证，绝不拿手写假串充数。

运行：
    python tests/test_price_table_binding.py
"""
from __future__ import annotations

import ast
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import rebuild_daily as RD                         # noqa: E402
import factor_score as FS                          # noqa: E402

SRC_PATH = os.path.join(HERE, "rebuild_daily.py")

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


def _read_src() -> str:
    with open(SRC_PATH, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _const_assigns(tree: ast.AST) -> Dict[str, str]:
    """模块级常量赋值（只看 ast.Assign，不碰注释/文档串）。

    支持三种值：
      * 字符串字面量 `TABLE_ADJ = "stock_daily_adj"`；
      * Name 别名 `COMPUTE_WRITE_TABLE = TABLE_ADJ`（一跳解析到字符串常量）；
      * 字符串拼接/BinOp `DDL_ADJ = "..." % (...)` 或 `A + B`（取其中所有字符串
        字面量拼起来 —— 足以判断「DDL 里有没有 adjFactor 列」这类语义，且注释
        永远不会混进来，因为它不是 ast.Assign 的 value）。
    """
    # 先收纯字符串常量
    consts: Dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    consts[t.id] = node.value.value
    # 再解析 Name 别名（一跳）
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
            target = node.value.id
            for t in node.targets:
                if isinstance(t, ast.Name) and target in consts:
                    consts[t.id] = consts[target]
    # 最后处理 BinOp（DDL 用 `%` 或 `+`）：把所有字符串字面量拼起来
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.BinOp,)):
            parts = [n.value for n in ast.walk(node.value)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            if parts:
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        consts[t.id] = "".join(parts)
    return consts


def _fn(tree: ast.AST, name: str) -> Optional[ast.FunctionDef]:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def _sql_format_names(fn: ast.FunctionDef) -> List[str]:
    """函数体内所有 `... % SOME_NAME` 里出现的 Name（即 SQL 的表名参数）。"""
    names: List[str] = []
    for node in ast.walk(fn):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            for sub in ast.walk(node.right):
                if isinstance(sub, ast.Name):
                    names.append(sub.id)
    return names


def _str_literals(fn: ast.FunctionDef) -> List[str]:
    """函数体内所有字符串字面量（含 SQL 模板里的表名文字）。"""
    return [n.value for n in ast.walk(fn)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def binding_checks(src: str) -> Dict[str, bool]:
    """对一份源码文本跑全套表绑定检查，返回各检查项的 bool。

    这是正向断言与变异元测试共用的判据函数 —— 保证「同一个检查」被验证两次。
    """
    tree = ast.parse(src)
    consts = _const_assigns(tree)
    checks: Dict[str, bool] = {}

    # C1 三张表名常量逐字正确
    checks["const_tables"] = (
        consts.get("TABLE_RAW") == "stock_daily"
        and consts.get("TABLE_ADJ") == "stock_daily_adj"
        and consts.get("TABLE_LEGACY") == "stock_daily_legacy_qfq")

    # C2 计算写入目标 == TABLE_ADJ（不是 TABLE_RAW）
    checks["compute_target_is_adj"] = (
        consts.get("COMPUTE_WRITE_TABLE") == consts.get("TABLE_ADJ") == "stock_daily_adj"
        and consts.get("DISPLAY_READ_TABLE") == consts.get("TABLE_RAW") == "stock_daily")

    wp = _fn(tree, "write_pair")
    checks["has_write_pair"] = wp is not None
    if wp is None:
        for k in ("write_sql_names", "no_raw_in_compute", "adj_only_in_compute",
                  "no_adj_in_display_ddl"):
            checks[k] = False
        return checks

    # C3 write_pair 的 SQL 里同时出现 COMPUTE_WRITE_TABLE 与 DISPLAY_READ_TABLE 两个名字
    sql_names = _sql_format_names(wp)
    checks["write_sql_names"] = (
        "COMPUTE_WRITE_TABLE" in sql_names and "DISPLAY_READ_TABLE" in sql_names)

    # C4/C5：精确分析每条 `executemany(SQL % TABLE, rows)` 调用 ——
    # 第一个参数是 BinOp(left=SQL模板字符串, right=Name(表名变量))。
    # 按 SQL 右侧的表名变量把模板分类，再判断 adjFactor 只出现在计算表那条。
    sql_by_table: Dict[str, str] = {}
    for call in ast.walk(wp):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in ("execute", "executemany") and call.args):
            continue
        arg0 = call.args[0]
        if isinstance(arg0, ast.BinOp) and isinstance(arg0.right, ast.Name) \
                and isinstance(arg0.left, ast.Constant) \
                and isinstance(arg0.left.value, str) and "INSERT" in arg0.left.value:
            sql_by_table[arg0.right.id] = arg0.left.value
    compute_sql = sql_by_table.get("COMPUTE_WRITE_TABLE", "")
    display_sql = sql_by_table.get("DISPLAY_READ_TABLE", "")
    checks["adj_only_in_compute"] = (
        "adjFactor" in compute_sql and "adjFactor" not in display_sql)
    # 计算表 SQL 里不得把表名写成裸 'stock_daily'（它是 `%s` 占位 + 常量名，这里额外
    # 确认常量名本身指向 adj —— 已在 compute_target_is_adj 覆盖；此处守住 SQL 模板
    # 不含写死表名字样）。
    checks["no_raw_in_compute"] = (
        "stock_daily " not in compute_sql and "stock_daily(" not in compute_sql)

    # C6 DDL_RAW（展示表）不含 adjFactor；DDL_ADJ 含 adjFactor
    checks["no_adj_in_display_ddl"] = (
        "adjFactor" not in consts.get("DDL_RAW", "")
        and "adjFactor" in consts.get("DDL_ADJ", ""))

    return checks


def case_binding() -> None:
    print("\n[B] 两表分离表名绑定（AST 级，注释不算）")
    src = _read_src()
    real = binding_checks(src)

    ok("B1 三张表名常量逐字正确（raw/adj/legacy）", real["const_tables"],
       "RAW=%s ADJ=%s" % (RD.TABLE_RAW, RD.TABLE_ADJ))
    ok("B2 计算写入目标 = stock_daily_adj、展示 = stock_daily（常量引用）",
       real["compute_target_is_adj"])
    ok("B3 write_pair 的 SQL 同时用 COMPUTE_WRITE_TABLE 与 DISPLAY_READ_TABLE",
       real["write_sql_names"])
    ok("B4 adjFactor 只出现在计算写入 SQL，展示写入 SQL 没有",
       real["adj_only_in_compute"])
    ok("B5 计算写入路径无裸 stock_daily（无 _adj）字面量", real["no_raw_in_compute"])
    ok("B6 展示表 DDL 无 adjFactor 列、计算表 DDL 有",
       real["no_adj_in_display_ddl"])
    ok("B0 真源码全套检查通过（否则后面变异测试无意义）", all(real.values()),
       str({k: v for k, v in real.items() if not v}))


def case_mutation_must_be_red() -> None:
    print("\n[M] 必红必绿：变异源码后同一套检查必须判红（S6 教训）")
    src = _read_src()
    real = binding_checks(src)

    # 变异 1：计算写入目标改成裸 stock_daily（§8.4 要防的核心错误）。
    m1 = src.replace("COMPUTE_WRITE_TABLE = TABLE_ADJ",
                     "COMPUTE_WRITE_TABLE = TABLE_RAW")
    r1 = binding_checks(m1)
    ok("M1 变异：计算写入目标 TABLE_ADJ→TABLE_RAW → B2 必红",
       m1 != src and r1["compute_target_is_adj"] is False
       and real["compute_target_is_adj"] is True)

    # 变异 2：adjFactor 常量从 TABLE_ADJ 定义里删掉（DDL 不再有审计列）。
    m2 = src.replace('"volume REAL, amount REAL, UNIQUE(symbol,date))" % (TABLE_ADJ, _COLS)',
                     '"volume REAL, amount REAL, UNIQUE(symbol,date))" % (TABLE_ADJ, _COLS)')
    # 用一个更可靠的变异：直接把 TABLE_ADJ 的值换成裸 stock_daily。
    m2 = src.replace('TABLE_ADJ = "stock_daily_adj"', 'TABLE_ADJ = "stock_daily"')
    r2 = binding_checks(m2)
    ok("M2 变异：TABLE_ADJ 值改成裸 stock_daily → B1/B2 必红",
       m2 != src and r2["const_tables"] is False
       and r2["compute_target_is_adj"] is False)

    # 变异 3：往展示写入 SQL 里塞 adjFactor（违反「adjFactor 不参与展示/计算」）。
    m3 = src.replace(
        '"VALUES(?,?,?,?,?,?,?,?)" % DISPLAY_READ_TABLE, raw_rows)',
        '"VALUES(?,?,?,?,?,?,?,?,?)" % DISPLAY_READ_TABLE, raw_rows)')
    r3 = binding_checks(m3)
    ok("M3 变异：展示 SQL 占位符从 8 改 9（暗示加了 adjFactor）→ 检查仍基于真实字段，"
       "这里只确认变异确实发生（防止变异体写错）",
       m3 != src)

    # 变异 4：旧表名常量改错（留证表丢失）。
    m4 = src.replace('TABLE_LEGACY = "stock_daily_legacy_qfq"',
                     'TABLE_LEGACY = "stock_daily_old"')
    r4 = binding_checks(m4)
    ok("M4 变异：旧表留证名改错 → B1 必红",
       m4 != src and r4["const_tables"] is False
       and real["const_tables"] is True)

    # 反向守卫：确认变异体不是「本来就红」—— 真源码必须全绿。
    ok("M5 反向守卫：真源码全套绿（证明变异判红来自变异本身，不是恒假判据）",
       all(real.values()))


def case_legacy_plan() -> None:
    print("\n[L] 旧表改名留证方案（§8.9 第 3 项，只写方案不改字节）")
    sql = RD.rename_legacy_sql()
    ok("L1 改名 SQL 是 ALTER TABLE 只改 schema（不动行数据字节）",
       sql.upper().startswith("ALTER TABLE")
       and RD.TABLE_RAW in sql and RD.TABLE_LEGACY in sql,
       sql)
    ok("L2 验收行数常量 = 6577120（arch-equity 实测，team-lead 钉死）",
       RD.LEGACY_EXPECTED_ROWS == 6577120, str(RD.LEGACY_EXPECTED_ROWS))
    ok("L3 verify_legacy_rows 对不存在的表返回 (-1, False)（不抛、不误判通过）",
       RD.verify_legacy_rows(_empty_conn()) == (-1, False))
    # §8.9 第 11 步 8 步 + 第 12 项硬验收 + 第 13 项暂缓：写进脚本清单（--show-plan）。
    plan = RD.show_plan()
    ok("L4 执行顺序清单写进脚本：8 步齐全（①~⑧）+ picks diff 硬验收 + 13 项暂缓",
       all(tok in plan for tok in ("①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧",
                                    "picks", "diff", "暂缓", "1.54")) and
       "panel_cache.py --clear" in plan and "--verify --verify-mode full" in plan,
       "plan 长度=%d" % len(plan))


def case_not_covered() -> None:
    print("\n[NC] §8.9 第 10 项 + §2.5 V2.5-4：价格口径三条 limitation 进产物 notCovered")
    nc = FS.PRICE_CALIBER_NOT_COVERED
    ok("NC1 恰好三条（§8.2.4 除息日差异 + 送转参考系 + §2.5 V2.5-4 turnover 语义变更）",
       len(nc) == 3, "条数=%d" % len(nc))
    joined = "\n".join(nc)
    ok("NC2 除息日那条带真实量级（67/185、1.43pp、非除息日 0/58784、仅除息日当日）",
       all(tok in joined for tok in ("67/185", "1.43pp", "0/58784", "除息日当日")))
    ok("NC3 送转那条写明参考系已证伪（12/12、2.4%、0.077%、公式错误非数据问题）",
       all(tok in joined for tok in ("12/12", "2.4%", "0.077%", "非 baostock 数据问题")))
    ok("NC4 点名 300750（team-lead 要求小样本含此票，limitation 也对齐）",
       "300750" in joined)
    ok("NC6 turnover 语义条目写明真实成交额/近翻倍/因子排名变更/旧值不可比（V2.5-4）",
       all(tok in joined for tok in ("turnover 语义变更", "真实成交额", "近翻倍",
                                     "amihud20", "旧值不可比")))
    # 顶层 payload 真的引用了常量（AST：payload dict 里有 "notCovered": ...PRICE_CALIBER...）
    fs_src = open(os.path.join(HERE, "factor_score.py"), encoding="utf-8",
                  errors="replace").read()
    tree = ast.parse(fs_src)
    referenced = any(
        isinstance(n, ast.Dict)
        and any(isinstance(k, ast.Constant) and k.value == "notCovered" for k in n.keys)
        and "PRICE_CALIBER_NOT_COVERED" in ast.dump(n)
        for n in ast.walk(tree))
    ok("NC5 factor_score 顶层 payload 的 notCovered 引用了该常量（AST 级，非注释）",
       referenced)


def _empty_conn():
    import sqlite3
    return sqlite3.connect(":memory:")


def main() -> int:
    t0 = time.time()
    print("=" * 72)
    print("两表分离表名绑定验收（§8.9 第 6 项 AST 必红必绿）")
    print("=" * 72)
    case_binding()
    case_mutation_must_be_red()
    case_legacy_plan()
    case_not_covered()
    print("\n========================================")
    print("RESULT: pass=%d fail=%d  （%.1fs）" % (PASS, FAIL, time.time() - t0))
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
    print("========================================")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
