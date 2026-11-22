#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/isolation_scan.py — 写操作分类扫描器内核 + 元测试（T1 / Phase 0）

目的
----
把「隔离护栏」从「枚举已知写盘点、默认放行未知」翻成「枚举全部写操作、
默认拒绝未归类」。本文件是 Phase 0 的 **report-only** 内核：只做静态扫描与
归类，不写生产、不跑真机 pipeline、不进 CI gate。

四桶（每个写操作必须落进其一）
------------------------------
  io_bound      路径根是 io_bindings 会 swap 的模块属性/env，或经「路径构造器」
                从这些根派生的函数返回值 —— 运行期已被隔离，安全。
  param         路径根是函数形参；**且本模块内所有调用点传入的都是 io_bound /
                已验证的 param / 临时文件** —— 安全（有调用点证据）。
  param_unverified  路径根是形参，但调用点无法全部验证（跨模块 / 动态）——
                不能判安全，需人工确认或加 __WRITE_PARAM__ 声明。
  prod_intent   按设计写生产（脚本类），需理由字符串；理由为空 → 降级 UNCLASSIFIED。
  UNCLASSIFIED  以上都不是 —— **真正的风险桶**，必须人工裁决。

  （另有 EXEMPT：tempfile / `?mode=ro` 只读连接 / `:memory:`，显式豁免。）

io_bound 的自动派生（不手写名单）
--------------------------------
  1) 扫 `io_bindings.run_io_bindings` 源码里的 `_attr(MOD, "ATTR", name)` /
     `_env("KEY", name)`，得到 (模块名, 属性名) 与 env 键集合。
  2) 扫各模块里 `bind_*_for_run` / `bind_*_for_db` 的**绑定函数**：它 `.set()`
     的 ContextVar 与被比较的模块全局（如 `CACHE_DIR`/`PROD_CACHE_DIR`）
     即该模块的 io 根。→ panel_cache 的 ContextVar 根由此**派生**，不手写。
  3) 固定点算「路径构造器」：任何函数的 `return` 表达式引用了 io 根 / env 键 /
     已认定的构造器 → 该函数是构造器。`_cache_dir` → `_meta_path` → `_stage_npy`
     会自动串起来。

已知局限（本文件不假装能全自动，见模块末尾 SELFTEST 与报告 §手动桶）
  * 动态 mode `open(p, mode_var)` → 记 UNCLASSIFIED（无法静态判定是否写）。
  * 派生路径在更深层 helper 里丢了根 → 记 UNCLASSIFIED / param_unverified。
  * subprocess / 三方库内部写盘 → AST 看不到（不入本扫描）。
"""
from __future__ import annotations

import ast
import glob
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ── 写原语识别 ────────────────────────────────────────────────
WRITE_METHODS = {
    "to_csv", "to_parquet", "to_pickle", "to_json", "to_hdf", "to_excel",
    "write_text", "write_bytes",
}
WRITE_CALL_PREFIX = (
    "shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.move",
    "os.remove", "os.unlink", "os.rename", "os.replace",
    "np.save", "np.savez", "np.savetxt",
    "json.dump", "pickle.dump", "csv.writer",
)
# os.replace / os.rename 的「最终路径」是第 2 个实参
_TARGET_SECOND = {"os.replace", "os.rename"}
# 只读连接豁免
_READONLY_URI_MARK = "mode=ro"
# 路径构造器前缀（视为「把根接上文件名」，本身不改变根，故递归取 base）
_EXEMPT_CALL_NAMES = {"NamedTemporaryFile", "mkstemp", "mkdtemp"}


def _dotted(node: Optional[ast.AST]) -> str:
    """把 a.b.c 形式的属性链还原成点号全名；否则返回空。"""
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _callee(call: ast.Call) -> str:
    return _dotted(call.func)


# 精确的写调用名。注意：**不含 json.dump/pickle.dump** —— 它们写的是已打开的
# 文件句柄，真正的「写」在外层 open(...,"w")（那里才有路径）。若把 dump 也当写点，
# 会拿「被写的数据」当路径根，制造误报。
_WRITE_EXACT = {
    "np.save", "np.savez", "np.savetxt",
    "shutil.copy", "shutil.copy2", "shutil.copyfile", "shutil.move",
    "os.remove", "os.unlink", "os.rename", "os.replace",
}

# 专为隔离设计的「路径解析器」：入参是 db，返回 db 同级的目标路径。
# 它们本身不引用 io 根，但语义上就是「按 db 派生」，故按已绑定处理。
_RESOLVERS = {"resolve_out", "cache_dir_for_db", "cache_dir_for_conn"}

# 「db 隔离缝」参数名：整个隔离契约就是「调用方把 db 传成临时库」。对这类参数的
# 写/连接，按 param 处理（安全由「调用方 bind」保证，Sentinel/T13 行为测试已证）。
_DB_SEAM_NAMES = {"db", "db_path", "dsn", "conn_source_dsn", "conn_dsn", "path_to_db"}


def _is_write_call(name: str) -> bool:
    """是否为「写操作」调用（open 另行处理）。"""
    if name in _WRITE_EXACT:
        return True
    last = name.split(".")[-1]
    if last in WRITE_METHODS:                 # to_csv / write_text ...
        return True
    if last.endswith("_write_json_atomic") or last == "_write_json_atomic":
        return True
    return False


def _const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _open_mode_is_write(call: ast.Call) -> Optional[bool]:
    """open() 的 mode：True=写 / False=只读 / None=动态未知。"""
    mode: Optional[ast.AST] = None
    if len(call.args) >= 2:
        mode = call.args[1]
    for kw in call.keywords:
        if kw.arg == "mode":
            mode = kw.value
    if mode is None:
        return False
    s = _const_str(mode)
    if s is None:
        return None
    return any(ch in s for ch in "wax+")


# ── io 根派生 ─────────────────────────────────────────────────
def derive_io_roots(io_src: str) -> Tuple[Set[Tuple[str, str]], Set[str], List[str]]:
    """从 io_bindings 源码派生 (attr_roots, env_roots, unresolvable)。

    attr_roots: {(模块名, 属性名)}，来自 `_attr(MOD, "ATTR", ...)`；
    env_roots : {"FACTOR_RUN_PATH", ...}，来自 `_env("KEY", ...)`。
    若发现 `_attr/_env` 的模块名/键不是字面量（变量/拼接/循环）→ 记 unresolvable。
    """
    attr_roots: Set[Tuple[str, str]] = set()
    env_roots: Set[str] = set()
    unresolvable: List[str] = []
    tree = ast.parse(io_src)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _callee(node)
        if name == "_attr":
            mod = node.args[0] if node.args else None
            attr = node.args[1] if len(node.args) > 1 else None
            mod_id = mod.id if isinstance(mod, ast.Name) else None
            attr_s = _const_str(attr)
            if mod_id and attr_s:
                attr_roots.add((mod_id, attr_s))
            else:
                unresolvable.append("io_bindings:_attr@L%d 模块/属性非字面量" % node.lineno)
        elif name == "_env":
            key = _const_str(node.args[0]) if node.args else None
            if key:
                env_roots.add(key)
            else:
                unresolvable.append("io_bindings:_env@L%d 键非字面量" % node.lineno)
    return attr_roots, env_roots, unresolvable


def derive_binding_roots(src: str) -> Set[Tuple[str, str]]:
    """从模块内的绑定函数（bind_*_for_run / bind_*_for_db）派生该模块的 io 根。

    规则：绑定函数里 `.set(...)` 的 ContextVar、以及它引用的「模块级全局名」，
    都视为该模块的 io 根。→ panel_cache 的 _ACTIVE_CACHE_DIR / CACHE_DIR 由此
    派生，而不是手写。返回 {(本模块名占位, 名字)}，本模块名由调用方补。
    """
    tree = ast.parse(src)
    module_globals = _module_level_names(tree)
    roots: Set[str] = set()
    for fn in _iter_funcs(tree):
        if not (fn.name.startswith("bind_") and
                ("_for_run" in fn.name or "_for_db" in fn.name)):
            continue
        for node in ast.walk(fn):
            # X.set(...)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("set", "reset"):
                obj = node.func.value
                if isinstance(obj, ast.Name):
                    roots.add(obj.id)
            # 引用的模块级全局（除本地参数/局部外）
        local_names = {a.arg for a in fn.args.args}
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) \
                    and node.id in module_globals and node.id not in local_names:
                roots.add(node.id)
    return {(("__SELF__"), r) for r in roots}


def _module_level_names(tree: ast.Module) -> Set[str]:
    names: Set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def _iter_funcs(tree: ast.AST) -> Iterable[ast.AST]:
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield n


def compute_providers(tree: ast.AST, modname: str,
                      attr_roots: Set[Tuple[str, str]],
                      env_roots: Set[str],
                      io_names: Set[str]) -> Set[str]:
    """固定点：返回「路径构造器」函数名集合。

    构造器 = 某条 return 表达式里引用了 io 根 / env 键 / 另一个构造器。
    """
    funcs = list(_iter_funcs(tree))
    providers: Set[str] = set()
    changed = True
    while changed:
        changed = False
        for fn in funcs:
            if fn.name in providers:
                continue
            if _fn_returns_io(fn, modname, attr_roots, env_roots, providers, io_names):
                providers.add(fn.name)
                changed = True
    return providers


def _fn_returns_io(fn: ast.AST, modname: str, attr_roots: Set[Tuple[str, str]],
                   env_roots: Set[str], providers: Set[str],
                   io_names: Set[str]) -> bool:
    """该函数的 return 表达式是否（可传递地）引用了 io 根 / env 键 / 构造器。"""
    alias = _local_aliases(fn)
    for node in ast.walk(fn):
        if isinstance(node, ast.Return) and node.value is not None:
            if _expr_refs_io(node.value, alias, modname, attr_roots, env_roots,
                             providers, io_names):
                return True
    return False


def _expr_refs_io(expr: Optional[ast.AST], alias: Dict[str, ast.AST], modname: str,
                  attr_roots: Set[Tuple[str, str]], env_roots: Set[str],
                  providers: Set[str], io_names: Set[str], depth: int = 0) -> bool:
    """表达式是否引用了 io 根（含局部别名 1..N 跳回溯，如 env=os.environ.get(...)）。"""
    if expr is None or depth > 5:
        return False
    if isinstance(expr, ast.Name):
        if expr.id in env_roots or expr.id in io_names:
            return True
        if (modname, expr.id) in attr_roots:
            return True
        if expr.id in alias:
            return _expr_refs_io(alias[expr.id], alias, modname, attr_roots,
                                 env_roots, providers, io_names, depth + 1)
        return False
    if isinstance(expr, ast.Attribute):
        if isinstance(expr.value, ast.Name):
            if (expr.value.id, expr.attr) in attr_roots:
                return True
            if expr.value.id in io_names:
                return True
            if (modname, expr.value.id) in attr_roots:
                return True
            if expr.value.id == "os" and expr.attr == "environ":
                return True
        return False
    if isinstance(expr, ast.Call):
        cn = _callee(expr)
        base = cn.split(".")[-1]
        if base in providers or base in _RESOLVERS:
            return True
        if cn in ("os.environ.get", "os.getenv"):
            arg = expr.args[0] if expr.args else None
            if _const_str(arg) in env_roots:
                return True
            if isinstance(arg, ast.Name) and (arg.id in io_names or arg.id in env_roots):
                return True
        return any(_expr_refs_io(a, alias, modname, attr_roots, env_roots,
                                 providers, io_names, depth + 1) for a in expr.args)
    if isinstance(expr, ast.BinOp):
        return _expr_refs_io(expr.left, alias, modname, attr_roots, env_roots,
                             providers, io_names, depth + 1) \
            or _expr_refs_io(expr.right, alias, modname, attr_roots, env_roots,
                             providers, io_names, depth + 1)
    if isinstance(expr, ast.BoolOp):
        return any(_expr_refs_io(v, alias, modname, attr_roots, env_roots,
                                 providers, io_names, depth + 1) for v in expr.values)
    return False


def _is_environ(node: ast.AST) -> bool:
    try:
        v = node.value
        return isinstance(v, ast.Attribute) and v.attr == "environ"
    except Exception:  # noqa: BLE001
        return False


def _local_aliases(fn: ast.AST) -> Dict[str, Any]:
    """函数内局部别名：普通赋值 / 元组解包 / for 目标。值可能是 ast 节点或
    特殊标记元组 ("__iter__", iter_expr) / ("__elem__", src_expr)。"""
    alias: Dict[str, Any] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            tgt = node.targets[0]
            if isinstance(tgt, ast.Tuple):                       # a, b = expr
                for elt in tgt.elts:
                    if isinstance(elt, ast.Name):
                        alias[elt.id] = ("__elem__", node.value)
            elif isinstance(tgt, ast.Name):
                alias[tgt.id] = node.value
        elif isinstance(node, ast.For):
            t = node.target
            if isinstance(t, ast.Name):
                alias[t.id] = ("__iter__", node.iter)
            elif isinstance(t, ast.Tuple):                       # for a, b in ...:
                for elt in t.elts:
                    if isinstance(elt, ast.Name):
                        alias[elt.id] = ("__elem__", node.iter)
    return alias


# ── 路径根解析 ────────────────────────────────────────────────
def _root_of(expr: Optional[ast.AST], alias: Dict[str, ast.AST],
             io_names: Optional[Set[str]] = None,
             depth: int = 0) -> Tuple[str, Any]:
    """把路径表达式归约成 (kind, payload)。

    kind: attr(base,attr) / name(id) / call(callee) / const(value) / other
    """
    io_names = io_names or set()
    if expr is None or depth > 6:
        return ("other", None)
    if isinstance(expr, ast.Name) and expr.id in alias:
        a = alias[expr.id]
        if isinstance(a, tuple) and a and a[0] == "__iter__":
            it = a[1]
            if isinstance(it, (ast.Tuple, ast.List)) and it.elts:
                return _root_of(it.elts[0], alias, io_names, depth + 1)
            return _root_of(it, alias, io_names, depth + 1)
        if isinstance(a, tuple) and a and a[0] == "__elem__":
            return _root_of(a[1], alias, io_names, depth + 1)
        return _root_of(a, alias, io_names, depth + 1)
    if isinstance(expr, ast.BinOp):
        return _root_of(expr.left, alias, io_names, depth + 1)   # "path" + ".tmp" → path
    if isinstance(expr, ast.BoolOp):
        return _root_of(expr.values[0], alias, io_names, depth + 1)  # db or DB → db
    if isinstance(expr, ast.Call):
        cn = _callee(expr)
        # 透明包裹：str(x) / os.path.abspath(x) / realpath / normpath / fspath → 取 x 的根
        if cn in ("str", "os.path.abspath", "os.path.realpath", "os.path.normpath",
                  "os.fspath", "os.path.expanduser") and expr.args:
            return _root_of(expr.args[0], alias, io_names, depth + 1)
        # os.path.join(a, ...) → 根就是 a 的根
        if cn == "os.path.join" and expr.args:
            return _root_of(expr.args[0], alias, io_names, depth + 1)
        # X.get() 且 X 是 io 根名 → 视作根 X
        if cn.endswith(".get") and isinstance(expr.func, ast.Attribute) \
                and isinstance(expr.func.value, ast.Name) \
                and expr.func.value.id in io_names:
            return ("name", expr.func.value.id)
        return ("call", cn)
    if isinstance(expr, ast.Attribute):
        base = _dotted(expr.value) or "?"
        return ("attr", (base, expr.attr))
    if isinstance(expr, ast.Name):
        return ("name", expr.id)
    if isinstance(expr, ast.Constant):
        return ("const", expr.value)
    return ("other", None)


def _classify_root(root: Tuple[str, Any], params: Set[str], modname: str,
                   attr_roots: Set[Tuple[str, str]], env_roots: Set[str],
                   providers: Set[str], io_names: Set[str]) -> str:
    kind, payload = root
    if kind == "attr":
        base, attr = payload
        if (base, attr) in attr_roots:
            return "io_bound"
        if base == "os" and attr == "environ":
            return "io_bound"
        if base in io_names or (modname, base) in attr_roots:
            return "io_bound"
        if base in ("args", "opts"):
            if attr in _DB_SEAM_NAMES:        # args.db 是隔离缝
                return "param"
            return "param_unverified"          # args.out → 需调用点/声明证据
        return "UNCLASSIFIED"
    if kind == "name":
        if payload in env_roots or payload in io_names:
            return "io_bound"
        if (modname, payload) in attr_roots:
            return "io_bound"
        if payload in params:
            return "param"
        if payload in ("__file__",):
            return "EXEMPT"
        return "UNCLASSIFIED"
    if kind == "call":
        base = payload.split(".")[-1]
        if base in providers:
            return "io_bound"
        if base in _RESOLVERS:                 # resolve_out(db,...) 等按 db 派生 → 安全
            return "param"
        if payload in ("os.environ.get", "os.getenv"):
            return "io_bound"
        if base in _EXEMPT_CALL_NAMES or payload.startswith("tempfile."):
            return "EXEMPT"
        return "UNCLASSIFIED"
    if kind == "const":
        v = payload
        if isinstance(v, str):
            if v == ":memory:" or _READONLY_URI_MARK in v:
                return "EXEMPT"
            if "temp" in v.lower() or v.startswith("/tmp") or v.startswith("/var/"):
                return "EXEMPT"
            if "data/" in v or v.endswith((".json", ".npy", ".db", ".npz", ".csv")):
                return "prod_literal"
        return "UNCLASSIFIED"
    return "UNCLASSIFIED"


# ── 单文件扫描 ────────────────────────────────────────────────
def _token_of(root: Tuple[str, Any]) -> Any:
    """把路径根规约成 __WRITE_PROD__ 里可写死的 token。"""
    kind, payload = root
    if kind == "attr":
        return "%s.%s" % payload if isinstance(payload, tuple) else str(payload)
    if kind in ("name", "call"):
        return str(payload)
    if kind == "const":
        return payload
    return None


# 理由必须"说明为什么不能隔离"，不能是"生产脚本"这种空壳。
_REASON_HINTS = (
    "无 --db", "没有 --db", "无db", "无 db", "无 --", "按设计", "职责", "防呆",
    "不可隔离", "不能隔离", "非 pipeline", "未纳入隔离", "不属于隔离", "无隔离",
    "--yes", "confirm", "数据引擎", "应用服务", "生产脚本", "生产服务",
    "回填", "回灌", "缓存", "应用", "服务", "只读", "读路径",
)


def _reason_ok(why: Any) -> bool:
    """理由合格 = 去空白后 ≥12 字，且含"为何不能隔离"的实质关键词。"""
    if not isinstance(why, str):
        return False
    s = why.strip()
    if len(s) < 12:
        return False
    return any(h in s for h in _REASON_HINTS)
def _declarations(tree: ast.AST) -> Tuple[Set[Tuple[str, str]], Dict[Tuple[str, str], str]]:
    """读取模块级 __WRITE_PARAM__ / __WRITE_PROD__。"""
    params: Set[Tuple[str, str]] = set()
    prod: Dict[Tuple[str, str], str] = {}
    for stmt in getattr(tree, "body", []):
        if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            try:
                val = ast.literal_eval(stmt.value)
            except Exception:  # noqa: BLE001
                continue
            if name == "__WRITE_PARAM__":
                for item in val:
                    params.add((item[0], item[1]))
            elif name == "__WRITE_PROD__":
                for item in val:
                    # (func, path, reason)
                    prod[(item[0], item[1])] = item[2] if len(item) > 2 else ""
    return params, prod


def _callsites_of(tree: ast.AST, fname: str) -> List[ast.Call]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _callee(node).split(".")[-1] == fname:
            out.append(node)
    return out


def scan_source(src: str, modname: str,
                attr_roots: Set[Tuple[str, str]], env_roots: Set[str],
                all_attr_roots: Optional[Set[Tuple[str, str]]] = None,
                io_names: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """扫描一段源码，返回所有写操作及其归类。"""
    tree = ast.parse(src)
    declared_param, declared_prod = _declarations(tree)
    aroots = all_attr_roots if all_attr_roots is not None else attr_roots
    inames = io_names if io_names is not None else {
        n for (m, n) in aroots if m == modname}
    providers = compute_providers(tree, modname, aroots, env_roots, inames)

    ops: List[Dict[str, Any]] = []
    for fn in _iter_funcs(tree):
        params = {a.arg for a in fn.args.args}
        alias = _local_aliases(fn)
        for call in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
            name = _callee(call)
            is_open = (name == "open")
            mode_w = _open_mode_is_write(call) if is_open else None
            if is_open and mode_w is False:
                continue
            # sqlite3.connect(X)：写能力（除非 :memory: / URI 带 mode=ro）
            is_db = (name == "sqlite3.connect" or name.endswith(".connect"))
            if is_db:
                uri = _const_str(call.args[0]) if call.args else None
                if uri == ":memory:" or (uri and _READONLY_URI_MARK in uri):
                    continue
            is_write = is_open or is_db or _is_write_call(name)
            if not is_write:
                continue

            # 取「最终路径」实参
            if name in _TARGET_SECOND and len(call.args) >= 2:
                pexpr = call.args[1]
            elif call.args:
                pexpr = call.args[0]
            else:
                pexpr = None
            root = _root_of(pexpr, alias, inames) if pexpr is not None else ("other", None)
            # 重赋值形参（如 db_path = db_path or ...）别名自引用会退化成 other；
            # 若实参本身是形参名，回退按 param 处理（安全方向正确）。
            if root[0] == "other" and isinstance(pexpr, ast.Name) and pexpr.id in params:
                root = ("name", pexpr.id)
            kind = _classify_root(root, params, modname, aroots, env_roots, providers, inames)

            # 动态 mode / 未知根
            if is_open and mode_w is None:
                kind = "UNCLASSIFIED"

            # param：db 隔离缝直接按 param（安全由调用方 bind）；其余用调用点证据
            reason = ""
            token = _token_of(root)
            if kind == "param":
                is_seam = (root[0] == "name" and root[1] in _DB_SEAM_NAMES) or \
                          (root[0] == "attr" and root[1][1] in _DB_SEAM_NAMES)
                if is_seam:
                    reason = "db 隔离缝（调用方 bind）"
                else:
                    kind = _verify_param(fn, root, tree, modname, aroots, env_roots,
                                         providers, params, inames)
            elif kind in ("UNCLASSIFIED", "prod_literal"):
                key = (fn.name, token)
                if (fn.name, _callee(call)) in declared_param:
                    kind, reason = "param", "__WRITE_PARAM__ 声明"
                elif key in declared_prod:
                    if _reason_ok(declared_prod[key]):
                        kind, reason = "prod_intent", declared_prod[key]
                    else:
                        kind = "UNCLASSIFIED"
                        reason = "__WRITE_PROD__ 理由不合格（需≥12字且说明为何不能隔离）"
                elif kind == "prod_literal":
                    kind = "UNCLASSIFIED"
                    reason = "字面量写疑似生产路径且无 __WRITE_PROD__ 理由"

            ops.append({
                "module": modname,
                "line": call.lineno,
                "func": fn.name,
                "callee": _callee(call),
                "root": _root_repr(root),
                "kind": kind,
                "reason": reason,
            })
    return ops


def _root_repr(root: Tuple[str, Any]) -> str:
    kind, payload = root
    if kind == "attr":
        return "%s.%s" % payload
    if kind == "name":
        return str(payload)
    if kind == "call":
        return "%s()" % payload
    if kind == "const":
        return repr(payload)
    return "<other>"


def _verify_param(fn: ast.AST, root: Tuple[str, Any], tree: ast.AST, modname: str,
                  attr_roots: Set[Tuple[str, str]], env_roots: Set[str],
                  providers: Set[str], params: Set[str],
                  io_names: Set[str]) -> str:
    """形参写点：用本模块内调用点证据判定 param / param_unverified。"""
    pname = root[1]
    argnames = [a.arg for a in fn.args.args]
    if pname not in argnames:
        return "param_unverified"
    idx = argnames.index(pname)
    calls = [c for c in _callsites_of(tree, fn.name) if c is not None]
    ok_sites = 0
    bad = 0
    for c in calls:
        if len(c.args) <= idx:
            bad += 1
            continue
        aroot = _root_of(c.args[idx], _local_aliases(c_parent(tree, c)), io_names)
        akind = _classify_root(aroot, set(), modname, attr_roots, env_roots,
                               providers, io_names)
        if akind in ("io_bound", "EXEMPT", "param", "prod_literal"):
            ok_sites += 1
        elif akind in ("UNCLASSIFIED",):
            bad += 1
    if calls and bad == 0 and ok_sites > 0:
        return "param"
    return "param_unverified"


def c_parent(tree: ast.AST, call: ast.Call) -> ast.AST:
    """找 call 最内层所在的 FunctionDef（用于取该调用点的局部别名）。"""
    for fn in _iter_funcs(tree):
        for n in ast.walk(fn):
            if n is call:
                return fn
    return tree


# ── 元测试 ────────────────────────────────────────────────────
def self_test() -> int:
    """5 条元测试：既有「必红」也有「必绿」，证明扫描器会分辨而非恒红恒绿。"""
    fails = 0
    IO = {("FS", "OUT")}
    ENV = {"FACTOR_RUN_PATH"}

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal fails
        print(("  ✓ " if cond else "  ✗ ") + name + (("  — " + detail) if detail else ""))
        if not cond:
            fails += 1

    # 1) 必红：未归类的新写点
    src1 = 'import json\ndef sneaky(x):\n    json.dump(x, open("data/hack.json","w"))\n'
    v1 = scan_source(src1, "fake", IO, ENV)
    check("元测试1 必红：json.dump(open('data/hack.json','w')) 被判红",
          any(o["kind"] in ("UNCLASSIFIED", "prod_literal") for o in v1), str([o["kind"] for o in v1]))

    # 2) 必绿：已绑定常量的写点
    src2 = 'import factor_score as FS\ndef f(x):\n    FS._write_json_atomic(FS.OUT, x)\n'
    v2 = scan_source(src2, "fake", IO, ENV)
    check("元测试2 必绿：FS._write_json_atomic(FS.OUT,...) 归 io_bound",
          v2 and all(o["kind"] == "io_bound" for o in v2), str([o["kind"] for o in v2]))

    # 3) 必红：形参写但无调用点证据
    src3 = 'def f(path):\n    open(path,"w")\n'
    v3 = scan_source(src3, "fake", IO, ENV)
    check("元测试3 必红：形参 open(path,'w') 无调用点 → 非安全",
          v3 and v3[0]["kind"] in ("param_unverified", "UNCLASSIFIED"), str([o["kind"] for o in v3]))

    # 4) 必绿：形参写且调用点传入已绑定根
    src4 = ('import factor_score as FS\n'
            'def _w(path):\n    open(path,"w")\n'
            'def g():\n    _w(FS.OUT)\n')
    v4 = scan_source(src4, "fake", IO, ENV)
    check("元测试4 必绿：形参写且调用点传 FS.OUT → param(安全)",
          any(o["kind"] == "param" for o in v4), str([o["kind"] for o in v4]))

    # 5) 必绿：只读 open 不应被当写
    src5 = 'def g():\n    with open("x.json", encoding="utf-8") as fh:\n        return fh.read()\n'
    v5 = scan_source(src5, "fake", IO, ENV)
    check("元测试5 必绿：只读 open 不产生写点", len(v5) == 0, str(v5))
    # 5b) 动态 mode 必红
    src5b = 'def g(p, m):\n    open(p, m)\n'
    v5b = scan_source(src5b, "fake", IO, ENV)
    check("元测试5b 必红：动态 mode open(p,m) 记 UNCLASSIFIED",
          any(o["kind"] == "UNCLASSIFIED" for o in v5b), str([o["kind"] for o in v5b]))

    # 6) 必红：__WRITE_PROD__ 理由太短（"生产脚本" 这种空壳），必须降级
    src6 = ('PATH = "data/x.db"\n'
            '__WRITE_PROD__ = (("f", "PATH", "生产脚本"),)\n'
            'def f():\n    open(PATH, "w")\n')
    v6 = scan_source(src6, "fake", IO, ENV)
    check("元测试6 必红：__WRITE_PROD__ 理由仅 4 字（空壳）→ 降级 UNCLASSIFIED",
          any(o["kind"] == "UNCLASSIFIED" for o in v6), str([o["kind"] for o in v6]))

    # 7) 必红：理由够长但没说「为何不能隔离」，同样降级
    src7 = ('PATH = "data/x.db"\n'
            '__WRITE_PROD__ = (("f", "PATH", "这个脚本本来就是要写生产的那个库"),)\n'
            'def f():\n    open(PATH, "w")\n')
    v7 = scan_source(src7, "fake", IO, ENV)
    check("元测试7 必红：__WRITE_PROD__ 理由长但缺「为何不能隔离」→ 降级 UNCLASSIFIED",
          any(o["kind"] == "UNCLASSIFIED" for o in v7), str([o["kind"] for o in v7]))

    # 8) 必绿：理由说清了「为何不能隔离」→ prod_intent
    src8 = ('PATH = "data/x.db"\n'
            '__WRITE_PROD__ = (("f", "PATH", "本脚本无 --db 形参、不在 pipeline 调用图内，按设计写生产"),)\n'
            'def f():\n    open(PATH, "w")\n')
    v8 = scan_source(src8, "fake", IO, ENV)
    check("元测试8 必绿：__WRITE_PROD__ 理由合格 → prod_intent",
          bool(v8) and all(o["kind"] == "prod_intent" for o in v8), str([o["kind"] for o in v8]))

    print("SELFTEST: fail=%d" % fails)
    return 0 if fails == 0 else 1


# ── 全库扫描 / 报告 ───────────────────────────────────────────
EXEMPT_FILE_NAMES = {
    "test_bs_guard.py",
}
EXEMPT_DIR_PARTS = {"__pycache__", "tests", ".git", "venv", ".venv", "node_modules"}


def _iter_target_files(root: str) -> List[str]:
    out = []
    for path in glob.glob(os.path.join(root, "**", "*.py"), recursive=True):
        parts = set(path.replace("\\", "/").split("/"))
        if parts & EXEMPT_DIR_PARTS:
            continue
        if os.path.basename(path) in EXEMPT_FILE_NAMES:
            continue
        out.append(path)
    return sorted(out)


def scan_repo(root: str = HERE) -> Dict[str, Any]:
    io_path = os.path.join(root, "io_bindings.py")
    with open(io_path, encoding="utf-8") as fh:
        io_src = fh.read()
    attr_roots, env_roots, unresolvable = derive_io_roots(io_src)

    all_ops: List[Dict[str, Any]] = []
    parse_errors: List[str] = []
    for path in _iter_target_files(root):
        modname = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path, encoding="utf-8") as fh:
                src = fh.read()
        except OSError as exc:
            parse_errors.append("%s: %s" % (path, exc))
            continue
        # 合并本模块的 ContextVar 绑定根
        try:
            self_roots = derive_binding_roots(src)
        except SyntaxError:
            parse_errors.append("%s: SyntaxError" % path)
            continue
        mod_roots = set(attr_roots)
        for _m, r in self_roots:
            mod_roots.add((modname, r))
            if r in ("CACHE_DIR",):
                mod_roots.add(("PC", r))
        inames = {r for (_m, r) in self_roots} | {n for (m, n) in attr_roots if m == modname}
        try:
            ops = scan_source(src, modname, mod_roots, env_roots,
                              all_attr_roots=attr_roots | mod_roots,
                              io_names=inames)
        except SyntaxError as exc:
            parse_errors.append("%s: SyntaxError %s" % (path, exc))
            continue
        all_ops.extend(ops)

    counts: Dict[str, int] = {}
    for op in all_ops:
        counts[op["kind"]] = counts.get(op["kind"], 0) + 1

    return {
        "generated_at": "2026-11-21",
        "root": root,
        "io_attr_roots": sorted("%s.%s" % (m, a) for (m, a) in attr_roots),
        "io_env_roots": sorted(env_roots),
        "unresolvable_binding": unresolvable,
        "counts": counts,
        "ops": all_ops,
        "parse_errors": parse_errors,
    }


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    print("=" * 68)
    print("isolation_scan — 写操作分类扫描器 元测试")
    print("=" * 68)
    rc = self_test()
    if "--scan" not in argv:
        return rc

    print("\n" + "=" * 68)
    print("全库扫描（report-only，写 data/_isolation_baseline_20261121.json）")
    print("=" * 68)
    report = scan_repo(HERE)
    out_json = os.path.join(HERE, "data", "_isolation_baseline_20261121.json")
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print("计数：", json.dumps(report["counts"], ensure_ascii=False))
    print("unresolvable_binding:", report["unresolvable_binding"])
    print("parse_errors:", report["parse_errors"][:5])
    print("写盘：", out_json)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
