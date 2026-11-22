#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_io_bindings_failclosed.py — T12 缺口 1 的 fail-closed 单测。

背景（QA T12 复验）
------------------
旧的 `_run_io_bindings(db)` 只做一件事：把每个写盘点的「生产默认值」换成
`dirname(db)/同名`。若调用方传的 `db` 本身就在生产 `data/` 里（例如
`db="data/_probe.db"`），那么 `new` 与 `prod` 完全相同 —— 隔离形同虚设，
却**静默通过**，看起来"我隔离了"，其实一个字节都没隔离。

现在要求 fail-closed：这种就地隔离直接抛 `RuntimeError`，并且必须在**任何
swap 生效之前**抛出（`run_io_bindings` 保持纯计算），另留逃生阀
`SEQUOIA_ALLOW_INPLACE_ISOLATION=1` 给"确实要就地重建"的场景。

本文件只做**纯单元**验证，全程不写任何文件、不连数据库、不碰真实 `data/`：
用临时目录冒充"生产 data/"，因此哨兵可证伪（不是拿真实 data/ 当真）。

断言分四组
----------
A. 就地隔离必须 fail-closed，且抛错时进程状态**零改变**（环境变量 5 个、
   模块属性 6 个、panel_cache 运行期目录、整个 `os.environ` 快照）。
B. 逃生阀设为 1 时不再抛，且 swaps 为空（等价于"真机零改动"）。
C. 正向隔离仍在工作（防"全都不绑定"这种假绿），且 unbind 能逐项还原。
D. `resolve_out` 的三条不变式 + 相对默认值的 CWD 无关性。
"""

from __future__ import annotations

import ast
import os
import shutil
import sys
import tempfile
from typing import Any, Dict, List, Tuple

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import export_factor_api as EFA                    # noqa: E402
import factor_score as FS                          # noqa: E402
import io_bindings as IB                           # noqa: E402
import panel_cache as PC                           # noqa: E402
import rolling_eval as RE                          # noqa: E402

PASS = 0
FAIL = 0
FAILS: List[str] = []

# 全部写盘环境变量（与 io_bindings.run_io_bindings 里的 _env 清单一一对应）
WATCH_ENV: Tuple[str, ...] = (
    "FACTOR_RUN_PATH",
    "FACTOR_RUN_LOCK_PATH",
    "FACTOR_TS_DIR",
    "PANEL_REBUILD_PATH",
    "FACTOR_EVAL_PATH",
)

# 全部写盘模块属性（与 io_bindings.run_io_bindings 里的 _attr 清单一一对应）
WATCH_ATTR: Tuple[Tuple[Any, str], ...] = (
    (RE, "OUT_DEFAULT"),
    (FS, "EVAL"),
    (FS, "OUT"),
    (EFA, "EVAL"),
    (EFA, "SEG"),
    (EFA, "OUT"),
)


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


def _env_state() -> Dict[str, Any]:
    return {key: os.environ.get(key) for key in WATCH_ENV}


def _attr_state() -> Dict[str, Any]:
    return {("%s.%s" % (mod.__name__, attr)): getattr(mod, attr)
            for mod, attr in WATCH_ATTR}


def _mk_fake_prod(tmp: str) -> Tuple[str, str]:
    """造一个"假生产 data/"。返回 (prod_db, prod_data)。

    刻意**不**创建 `sequoia_v2.db` 文件本身 —— `run_io_bindings` 只做路径计算，
    不 open 数据库，所以不需要真库；这也顺带证明它没有偷偷连库。
    """
    prod_data = os.path.join(tmp, "data")
    os.makedirs(prod_data, exist_ok=True)
    return os.path.join(prod_data, "sequoia_v2.db"), prod_data


def case_inplace_fail_closed(tmp: str) -> None:
    """A：db 落在生产 data/ 内 → 必须抛，且抛错时状态零改变。"""
    print("\n[A] db 落在生产 data/ 内 → fail-closed（抛错时状态零改变）")
    prod_db, prod_data = _mk_fake_prod(tmp)
    # 关键：路径故意"绕一圈仍落在生产 data/"，顺带验证 abspath 归一化生效
    db = os.path.join(tmp, "data", "..", "data", "_probe.db")
    print("      prod_db = %s" % prod_db)
    print("      db      = %s   （abspath → %s）" % (db, os.path.abspath(db)))
    ok("前提：db 的 dirname 归一化后等于生产 data/",
       os.path.dirname(os.path.abspath(db)) == os.path.abspath(prod_data),
       os.path.dirname(os.path.abspath(db)))

    env_before = _env_state()
    attr_before = _attr_state()
    cache_before = PC._cache_dir()
    environ_before = dict(os.environ)
    allow_before = os.environ.get(IB.ALLOW_INPLACE_ENV)
    os.environ.pop(IB.ALLOW_INPLACE_ENV, None)      # 确保没有残留逃生阀

    raised: "BaseException | None" = None
    swaps_out: Any = "NEVER_RETURNED"
    try:
        swaps_out = IB.run_io_bindings(db, prod_db=prod_db)
    except RuntimeError as exc:                     # noqa: BLE001 — 这正是期望
        raised = exc
    except BaseException as exc:                    # noqa: BLE001
        raised = exc                                # 类型不对，下面单独判
    finally:
        if allow_before is None:
            os.environ.pop(IB.ALLOW_INPLACE_ENV, None)
        else:
            os.environ[IB.ALLOW_INPLACE_ENV] = allow_before

    ok("A1 就地隔离必须抛 RuntimeError（不是静默通过）",
       isinstance(raised, RuntimeError),
       type(raised).__name__ if raised is not None else "没有抛任何异常")
    message = str(raised) if raised is not None else ""
    ok("A2 报错文案点明「隔离失效」并给出逃生阀名，便于定位",
       ("隔离失效" in message) and (IB.ALLOW_INPLACE_ENV in message),
       message[:70])
    ok("A3 fail-closed 发生在 apply 之前：函数没有正常返回 swaps",
       swaps_out == "NEVER_RETURNED", repr(swaps_out))

    env_after = _env_state()
    ok("A4 抛错后 5 个写盘环境变量一个都没变",
       env_after == env_before,
       str([k for k in WATCH_ENV if env_after[k] != env_before[k]]))
    attr_after = _attr_state()
    ok("A5 抛错后 6 个模块路径属性一个都没变",
       attr_after == attr_before,
       str([k for k in attr_after if attr_after[k] != attr_before[k]]))
    ok("A6 抛错后 panel_cache 的运行期缓存目录仍指向生产（ContextVar 未绑）",
       PC._cache_dir() == cache_before,
       "%s → %s" % (cache_before, PC._cache_dir()))
    changed_env = [k for k in set(environ_before) | set(os.environ)
                   if environ_before.get(k) != os.environ.get(k)]
    ok("A7 抛错后整个 os.environ 快照逐键相同（没有任何隐藏副作用）",
       not changed_env, str(changed_env[:6]))

    # A8：绑定（bind_for_db）路径同样必须抛，且不能留下半个绑定
    raised2: "BaseException | None" = None
    try:
        IB.bind_for_db(db, prod_db=prod_db)
    except RuntimeError as exc:                     # noqa: BLE001
        raised2 = exc
    ok("A8 bind_for_db 同样 fail-closed（高层 API 没绕过这道闸）",
       isinstance(raised2, RuntimeError))
    ok("A9 bind_for_db 抛错后状态仍零改变",
       _env_state() == env_before and _attr_state() == attr_before
       and PC._cache_dir() == cache_before)

    # A10：换一个**真正**位于生产 data/ 的普通路径（不带 ..），同样要抛
    db_plain = os.path.join(prod_data, "_probe2.db")
    raised3: "BaseException | None" = None
    try:
        IB.run_io_bindings(db_plain, prod_db=prod_db)
    except RuntimeError as exc:                     # noqa: BLE001
        raised3 = exc
    ok("A10 普通就地路径（<prod data>/_probe2.db）也抛（不是只在 .. 用例上碰巧生效）",
       isinstance(raised3, RuntimeError))


def case_escape_hatch(tmp: str) -> None:
    """B：逃生阀置 1 → 不抛，且 swaps 为空（等价真机零改动）。"""
    print("\n[B] SEQUOIA_ALLOW_INPLACE_ISOLATION=1 逃生阀")
    prod_db, prod_data = _mk_fake_prod(tmp)
    db = os.path.join(prod_data, "_probe.db")

    saved_env = _env_state()
    saved_attr = _attr_state()
    saved_cache = PC._cache_dir()
    saved_flag = os.environ.get(IB.ALLOW_INPLACE_ENV)
    os.environ[IB.ALLOW_INPLACE_ENV] = "1"
    pc_token: Any = None
    swaps: Any = None
    try:
        swaps = IB.run_io_bindings(db, prod_db=prod_db)
    except BaseException as exc:                    # noqa: BLE001
        ok("B1 逃生阀生效：设 1 后不再抛 RuntimeError", False,
           "%s: %s" % (type(exc).__name__, exc))
    else:
        ok("B1 逃生阀生效：设 1 后不再抛 RuntimeError", True)
    finally:
        if swaps is not None:
            _swaps, pc_token = swaps
        PC.unbind_cache_dir_for_run(pc_token)
        if saved_flag is None:
            os.environ.pop(IB.ALLOW_INPLACE_ENV, None)
        else:
            os.environ[IB.ALLOW_INPLACE_ENV] = saved_flag
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for mod, attr in WATCH_ATTR:
            setattr(mod, attr, saved_attr["%s.%s" % (mod.__name__, attr)])

    if swaps is not None:
        swap_list, _token = swaps
        ok("B2 逃生阀时 swaps 为空 —— 就地放行等价「真机零改动」，不做无意义 set/restore",
           swap_list == [], "n=%d" % len(swap_list))
    else:
        ok("B2 逃生阀时 swaps 为空 —— 就地放行等价「真机零改动」，不做无意义 set/restore",
           False, "上一步已失败")
    ok("B3 逃生阀用例跑完，环境变量/属性/缓存目录已全部还原到用例前状态",
       _env_state() == saved_env and _attr_state() == saved_attr
       and PC._cache_dir() == saved_cache)


def case_positive_isolation(tmp: str) -> None:
    """C：正向隔离仍然生效 + unbind 全还原（防"干脆都不绑定"的假绿）。"""
    print("\n[C] 正向隔离仍生效 + unbind 逐项还原")
    prod_db, prod_data = _mk_fake_prod(tmp)
    iso_dir = os.path.join(tmp, "iso")
    iso_db = os.path.join(iso_dir, "sample.db")

    env_before = _env_state()
    attr_before = _attr_state()
    cache_before = PC._cache_dir()
    populated = [k for k, v in env_before.items() if v is not None]
    ok("C0 前提：用例开始前这些写盘环境变量都未设置（否则下面的断言会失真）",
       not populated, str(populated))

    token = IB.bind_for_db(iso_db, prod_db=prod_db)
    try:
        ok("C1 FACTOR_TS_DIR 被绑到 db 同级 factor_ts（不再是生产 data/factor_ts）",
           os.path.abspath(os.environ.get("FACTOR_TS_DIR") or "")
           == os.path.abspath(os.path.join(iso_dir, "factor_ts")),
           os.environ.get("FACTOR_TS_DIR"))
        ok("C2 FACTOR_RUN_PATH / LOCK / REBUILD / EVAL 四个 env 全部跟随 db",
           all(os.path.abspath(os.environ.get(k) or "")
               == os.path.abspath(os.path.join(iso_dir, os.path.basename(
                   os.environ.get(k) or ""))) for k in WATCH_ENV),
           str({k: os.environ.get(k) for k in WATCH_ENV}))
        ok("C3 FS.OUT 被绑到 db 同级 factor_score.json",
           os.path.abspath(FS.OUT) == os.path.abspath(
               os.path.join(iso_dir, "factor_score.json")), FS.OUT)
        ok("C4 FS.EVAL / EFA.EVAL 被绑到 db 同级 factor_eval.json",
           os.path.abspath(FS.EVAL) == os.path.abspath(EFA.EVAL)
           == os.path.abspath(os.path.join(iso_dir, "factor_eval.json")),
           "%s / %s" % (FS.EVAL, EFA.EVAL))
        ok("C5 EFA.SEG / EFA.OUT 被绑到 db 同级",
           os.path.abspath(EFA.SEG) == os.path.abspath(
               os.path.join(iso_dir, "segment_ic.json"))
           and os.path.abspath(EFA.OUT) == os.path.abspath(
               os.path.join(iso_dir, "factor_api.json")),
           "%s / %s" % (EFA.SEG, EFA.OUT))
        ok("C6 RE.OUT_DEFAULT 被绑到 db 同级 factor_rolling.json",
           os.path.abspath(RE.OUT_DEFAULT) == os.path.abspath(
               os.path.join(iso_dir, "factor_rolling.json")), RE.OUT_DEFAULT)
        ok("C7 panel_cache 运行期目录绑到 db 同级 panel_cache（ContextVar，不改全局）",
           PC._cache_dir() == os.path.join(iso_dir, "panel_cache"),
           PC._cache_dir())
        ok("C8 隔离期间没有真的创建任何目录/文件（bind 只算路径，不写盘）",
           not os.path.exists(iso_dir), iso_dir)
    finally:
        IB.unbind(token)

    ok("C9 unbind 后 5 个 env 全部还原（未设置过的回到未设置）",
       _env_state() == env_before,
       str({k: os.environ.get(k) for k in WATCH_ENV}))
    ok("C10 unbind 后 6 个属性全部还原",
       _attr_state() == attr_before,
       str({k: v for k, v in _attr_state().items() if attr_before.get(k) != v}))
    ok("C11 unbind 后 panel_cache 运行期目录还原到生产",
       PC._cache_dir() == cache_before, PC._cache_dir())

    # C12：真机不变式 —— db == 生产库时绑定为空（生产行为逐字节不变）
    swaps, pc_tok = IB.run_io_bindings(prod_db, prod_db=prod_db)
    PC.unbind_cache_dir_for_run(pc_tok)
    ok("C12 真机（db == 生产库）绑定必为空：生产行为零改动",
       swaps == [], "n=%d" % len(swaps))

    # C13：调用方已显式指到非生产 → 尊重，不覆盖（不变式 2）
    saved_ts = os.environ.get("FACTOR_TS_DIR")
    os.environ["FACTOR_TS_DIR"] = os.path.join(tmp, "explicit_ts")
    try:
        swaps2, pc_tok2 = IB.run_io_bindings(iso_db, prod_db=prod_db)
        PC.unbind_cache_dir_for_run(pc_tok2)
        touched = [t for kind, t, _o, _n in swaps2
                   if kind == "env" and t == "FACTOR_TS_DIR"]
        ok("C13 调用方显式指定的非生产路径被尊重，不被覆盖（不变式 2）",
           not touched, str(touched))
    finally:
        if saved_ts is None:
            os.environ.pop("FACTOR_TS_DIR", None)
        else:
            os.environ["FACTOR_TS_DIR"] = saved_ts


def case_relative_default(tmp: str) -> None:
    """D：相对默认值不依赖 CWD（`factor_score`/`export_factor_api` 的真实写法）。"""
    print("\n[D] 相对默认值 'data/xxx.json' 的 CWD 无关性 + resolve_out 不变式")
    prod_db, prod_data = _mk_fake_prod(tmp)
    iso_dir = os.path.join(tmp, "iso2")
    iso_db = os.path.join(iso_dir, "sample.db")

    saved_fs_out = FS.OUT
    saved_efa_out = EFA.OUT
    saved_cwd = os.getcwd()
    cwd_probe = tempfile.mkdtemp(prefix="io_bindings_cwd_")
    try:
        # 复刻真实默认值写法：相对路径
        FS.OUT = "data/factor_score.json"
        EFA.OUT = "data/factor_api.json"
        os.chdir(cwd_probe)
        swaps, pc_tok = IB.run_io_bindings(iso_db, prod_db=prod_db)
        PC.unbind_cache_dir_for_run(pc_tok)
        targets = {t: new for kind, t, _o, new in swaps if kind == "attr"}
        fs_new = targets.get((FS, "OUT"))
        efa_new = targets.get((EFA, "OUT"))
        ok("D1 相对默认值在**任意 CWD** 下仍被判为生产默认并绑定（旧的 abspath 比对会漏）",
           fs_new is not None and efa_new is not None,
           "cwd=%s FS.OUT→%s" % (os.getcwd(), fs_new))
        ok("D2 绑定结果指向 db 同级（绝对路径，与 CWD 无关）",
           fs_new is not None and os.path.abspath(fs_new) == os.path.abspath(
               os.path.join(iso_dir, "factor_score.json")), str(fs_new))
    finally:
        os.chdir(saved_cwd)
        shutil.rmtree(cwd_probe, ignore_errors=True)
        FS.OUT = saved_fs_out
        EFA.OUT = saved_efa_out

    prod_default_score = os.path.join(prod_data, "factor_score.json")
    ok("D3 resolve_out：真机（db == 生产库）原样返回，零改动",
       IB.resolve_out(prod_db, prod_default_score, prod_db=prod_db)
       == prod_default_score)
    other = os.path.join(tmp, "somewhere_else.json")
    ok("D4 resolve_out：调用方显式指到别处 → 原样返回（不变式 2）",
       IB.resolve_out(iso_db, other, prod_db=prod_db) == other, other)
    ok("D5 resolve_out：裸文件名不当生产默认（避免误改调用方显式指定）",
       IB.resolve_out(iso_db, "factor_score.json", prod_db=prod_db)
       == "factor_score.json")
    ok("D6 resolve_out：生产默认 + 隔离库 → 重定向到 db 同级同名文件",
       os.path.abspath(IB.resolve_out(iso_db, prod_default_score, prod_db=prod_db))
       == os.path.abspath(os.path.join(iso_dir, "factor_score.json")))
    ok("D7 resolve_out：相对默认值 'data/factor_score.json' 同样被重定向（CWD 无关）",
       os.path.abspath(IB.resolve_out(iso_db, "data/factor_score.json",
                                      prod_db=prod_db))
       == os.path.abspath(os.path.join(iso_dir, "factor_score.json")))
    raised: "BaseException | None" = None
    try:
        IB.resolve_out(os.path.join(prod_data, "_probe3.db"), prod_default_score,
                       prod_db=prod_db)
    except RuntimeError as exc:                     # noqa: BLE001
        raised = exc
    ok("D8 resolve_out 与 run_io_bindings 共用同一道 fail-closed 闸",
       isinstance(raised, RuntimeError))
    saved_flag = os.environ.get(IB.ALLOW_INPLACE_ENV)
    os.environ[IB.ALLOW_INPLACE_ENV] = "1"
    try:
        inplace = IB.resolve_out(os.path.join(prod_data, "_probe3.db"),
                                 prod_default_score, prod_db=prod_db)
        ok("D9 逃生阀下 resolve_out 返回生产原路径（就地写）",
           os.path.abspath(inplace) == os.path.abspath(prod_default_score), inplace)
    finally:
        if saved_flag is None:
            os.environ.pop(IB.ALLOW_INPLACE_ENV, None)
        else:
            os.environ[IB.ALLOW_INPLACE_ENV] = saved_flag

    ok("D10 用例结束：FS.OUT / EFA.OUT 已还原为原模块默认值（没污染后续用例）",
       FS.OUT == saved_fs_out and EFA.OUT == saved_efa_out)


def _module_fn(path: str, name: str) -> "ast.AST | None":
    """取模块顶层函数节点的 AST（找不到返回 None）。"""
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def _call_repr(call: ast.Call) -> str:
    """把调用点压成 `io_bindings.bind_for_db` / `FR.acquire_lock` / `f` 形式。"""
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return "%s.%s" % (func.value.id, func.attr)
    if isinstance(func, ast.Name):
        return func.id
    return "?"


def _protected_tries(fn: ast.AST) -> List[Dict[str, Any]]:
    """收集函数内所有 Try，记录 body / finally / except 子树里出现的调用名集合。"""
    out: List[Dict[str, Any]] = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Try):
            continue
        body = {_call_repr(c) for stmt in node.body for c in ast.walk(stmt)
                if isinstance(c, ast.Call)}
        final = {_call_repr(c) for stmt in node.finalbody for c in ast.walk(stmt)
                 if isinstance(c, ast.Call)}
        handlers = {_call_repr(c) for h in node.handlers for stmt in h.body
                    for c in ast.walk(stmt) if isinstance(c, ast.Call)}
        out.append({"body": body, "finally": final, "except": handlers,
                    "n_body": len(node.body)})
    return out


def _bind_arg_is_args_db(fn: ast.AST) -> bool:
    """`bind_for_db` 的实参确实是 `args.db`（不是写死的生产库）。

    必须至少出现一次且每次都合规：若有人写成 `bind_for_db(DB)`（模块常量）或在
    测试里 `bind_for_db('data/sequoia_v2.db')`，就判红。
    """
    found = False
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Call)
                and _call_repr(node) == "io_bindings.bind_for_db"):
            continue
        if not node.args:
            return False
        arg = node.args[0]
        if not (isinstance(arg, ast.Attribute) and arg.attr == "db"
                and isinstance(arg.value, ast.Name) and arg.value.id == "args"):
            return False
        found = True
    return found


def _has_bind_then_tryfinally(fn: ast.AST) -> bool:
    """main 里是否「先 bind（在 try 之外，因为 bind 自己抛错时无 token 可还），
    再有一段 try/finally 把 unbind 放进 finally」。

    注意：bind **必须**在 try 之外 —— fail-closed 抛错时根本没有 token，也就不该
    调 unbind（`unbind(None)` 虽然是 no-op，但把 bind 放进 try 会让人误以为
    「bind 失败也要还原」。真正的不变式是「bind 成功后的所有退出路径都还原」。
    """
    has_bind = any(isinstance(node, ast.Call)
                   and _call_repr(node) == "io_bindings.bind_for_db"
                   for node in ast.walk(fn))
    if not has_bind:
        return False
    return any("io_bindings.unbind" in trie["finally"] and trie["n_body"] > 0
               for trie in _protected_tries(fn))


def _restores_on_early_return(fn: ast.AST) -> bool:
    """`acquire_lock` 那层 try 之后的 `if` 分支里，第一件事就是 `_restore`。

    lock 抢不到时函数会**提前 return**，不走最外层 finally 之外的路径 —— 若这里
    忘了还原，同进程后续调用会带着「已绑到临时目录」的全局状态跑。
    """
    for idx, stmt in enumerate(fn.body):
        if not isinstance(stmt, ast.Try):
            continue
        calls = {_call_repr(c) for s in stmt.body for c in ast.walk(s)
                 if isinstance(c, ast.Call)}
        if "FR.acquire_lock" not in calls:
            continue
        nxt = fn.body[idx + 1] if idx + 1 < len(fn.body) else None
        if not isinstance(nxt, ast.If):
            continue
        inner = {_call_repr(c) for s in nxt.body for c in ast.walk(s)
                 if isinstance(c, ast.Call)}
        if "_restore_run_io_bindings" in inner:
            return True
    return False


def case_cli_binding_source_guard() -> None:
    """缺口 2 / 缺口 3 的源码护栏（AST，不需要跑 pipeline，零写盘）。

    缺口 2：四个独立 CLI（factor_ts / factor_score / rolling_eval /
    export_factor_api）的 `main()` 必须把 `bind_for_db(args.db)` 之后的所有逻辑
    包进 try/finally，`unbind` 放 finally —— 否则 `--append --db <临时库>`
    会写进生产 `data/`，且中途抛异常会留下已绑定的全局状态。
    缺口 3：`run_factor_pipeline.run_pipeline` 里 `_run_io_bindings / _apply /
    acquire_lock` 必须整体在 try 内，异常时 `_restore` 后重抛；lock 抢不到而提前
    return 的分支也必须先 restore。
    """
    print("\n[E] 缺口 2/3 源码护栏（AST：CLI 绑定 + 异常必还原）")
    cli_modules = ("factor_ts.py", "factor_score.py", "rolling_eval.py",
                   "export_factor_api.py")
    for mod in cli_modules:
        fn = _module_fn(os.path.join(HERE, mod), "main")
        ok("E %s：main() 存在" % mod, fn is not None)
        if fn is None:
            continue
        ok("E %s：bind_for_db 的实参是 args.db（不写死生产库）" % mod,
           _bind_arg_is_args_db(fn))
        ok("E %s：bind 之后有 try/finally，unbind 在 finally（退出必还原）" % mod,
           _has_bind_then_tryfinally(fn))

    # factor_ts 不得重复绑 panel_cache：它走 ts_dir()/env，缓存是 pipeline 的事。
    ts_main = _module_fn(os.path.join(HERE, "factor_ts.py"), "main")
    ts_binds = {_call_repr(c) for c in ast.walk(ts_main) if isinstance(c, ast.Call)} \
        if ts_main is not None else set()
    ok("E factor_ts：没有额外绑 panel_cache（避免与 io_bindings 叠两层）",
       "PC.bind_cache_dir_for_run" not in ts_binds
       and "panel_cache.bind_cache_dir_for_run" not in ts_binds)

    # ── 缺口 3：acquire_lock 抛异常也要还原 ──
    rp_fn = _module_fn(os.path.join(HERE, "run_factor_pipeline.py"), "run_pipeline")
    ok("E run_factor_pipeline：找到 run_pipeline（缺口 3 扫描目标）",
       rp_fn is not None)
    if rp_fn is not None:
        guarded = [t for t in _protected_tries(rp_fn)
                   if {"_run_io_bindings", "_apply_run_io_bindings",
                       "FR.acquire_lock"} <= t["body"]]
        ok("E 缺口 3：_run_io_bindings / _apply / acquire_lock 三者同处一个 try body",
           bool(guarded), "n=%d" % len(guarded))
        ok("E 缺口 3：该 try 的 except 分支里有 _restore_run_io_bindings（异常必还原）",
           any("_restore_run_io_bindings" in t["except"] for t in guarded))
        ok("E 缺口 3：lock 失败提前 return 的分支也先 _restore（不留半个绑定）",
           _restores_on_early_return(rp_fn))

    # ── 元测试：证明上面的检测器不是永真式 ──
    fake_no_bind = ast.parse("def main():\n    args = 1\n    return 0\n").body[0]
    ok("E 元测试：没有 bind 的假 main 会被判红（检测器非永真）",
       not _has_bind_then_tryfinally(fake_no_bind)
       and not _bind_arg_is_args_db(fake_no_bind))
    fake_bad = ast.parse(
        "def main():\n"
        "    io_bindings.bind_for_db('data/sequoia_v2.db')\n"
        "    return 0\n").body[0]
    ok("E 元测试：把 bind 实参写死成生产库的假 main 会被判红",
       not _bind_arg_is_args_db(fake_bad))
    fake_unbind_in_body = ast.parse(
        "def main():\n"
        "    args = A()\n"
        "    tok = io_bindings.bind_for_db(args.db)\n"
        "    try:\n"
        "        io_bindings.unbind(tok)\n"
        "    except Exception:\n"
        "        pass\n").body[0]
    ok("E 元测试：把 unbind 写在 try body（而不是 finally）会被判红",
       not _has_bind_then_tryfinally(fake_unbind_in_body))
    fake_ok = ast.parse(
        "class A: pass\n"
        "def main():\n"
        "    args = A()\n"
        "    tok = io_bindings.bind_for_db(args.db)\n"
        "    try:\n"
        "        return 0\n"
        "    finally:\n"
        "        io_bindings.unbind(tok)\n").body[1]
    ok("E 元测试：正确写法（args.db + try/finally）会被判绿（检测器不会误伤）",
       _bind_arg_is_args_db(fake_ok) and _has_bind_then_tryfinally(fake_ok))
    fake_rp_bad = ast.parse(
        "def run_pipeline(db):\n"
        "    lock = FR.acquire_lock(run_id='x')\n"
        "    if not lock['ok']:\n"
        "        return 1\n").body[0]
    ok("E 元测试：acquire_lock 不在 try 里 / 提前 return 不 restore 的假源码会被判红",
       not _restores_on_early_return(fake_rp_bad)
       and not any({"_run_io_bindings", "FR.acquire_lock"} <= t["body"]
                   for t in _protected_tries(fake_rp_bad)))


def case_prod_guard_npz(tmp: str) -> None:
    """缺口 4：`prod_guard` 必须真的盯住 `factor_ts/*.npz`（并在 temp 里证明有牙齿）。

    事故形态：`meta.json` 一字未改、`factor_ts/*.npz` 却被临时库的小样本覆盖成
    (1,1) 零数组 —— 旧 WATCHED 只有 `factor_ts/meta.json`，这种写入完全隐身。

    这里刻意做最刁钻的一步：**改写头部字节后把 mtime 回填成原值**，让「size +
    mtime」看起来完全没变。若快照只记 stat，这一步会漏；只有前 4KB 哈希能抓到。
    """
    print("\n[G] 缺口 4：prod_guard 逐个盯 factor_ts/*.npz（并在 temp 里证明有牙齿）")
    import numpy as np
    import prod_guard as PG

    fake_data = os.path.join(tmp, "pg_data")
    fake_fts = os.path.join(fake_data, "factor_ts")
    os.makedirs(fake_fts, exist_ok=True)
    npz_path = os.path.join(fake_fts, "a.npz")
    np.savez(npz_path, v=np.zeros((2, 2), dtype="float32"))

    saved_data, saved_db = PG.PROD_DATA, PG.PROD_DB
    PG.PROD_DATA = fake_data
    PG.PROD_DB = os.path.join(fake_data, "no_such.db")   # 绝不连生产库
    try:
        before = PG.snapshot(deep=True)
        key = "glob:factor_ts/a.npz"
        ok("G1 deep 快照里出现 factor_ts/*.npz 的逐文件条目", key in before,
           str([k for k in before if k.startswith("glob:")]))
        ok("G2 计数键存在且等于 1（从无到有/从有到无也能被抓）",
           before.get("glob:factor_ts/*.npz#count") == 1,
           str(before.get("glob:factor_ts/*.npz#count")))
        sig = before.get(key)
        ok("G3 每项是 (mtime_ns, size, 前4KB sha256) 三元组，不是只记 mtime",
           isinstance(sig, tuple) and len(sig) == 3
           and isinstance(sig[0], int) and isinstance(sig[1], int)
           and isinstance(sig[2], str) and len(sig[2]) == 64, str(sig))
        ok("G4 deep=False 退回旧口径（不含 npz 逐文件条目，也不含计数键）",
           key not in PG.snapshot(deep=False)
           and "glob:factor_ts/*.npz#count" not in PG.snapshot(deep=False))

        # 改写头部、回填 mtime —— size 与 mtime 全都不变，只有哈希会变
        st = os.stat(npz_path)
        with open(npz_path, "rb") as fh:
            raw = bytearray(fh.read())
        raw[100] ^= 0xFF
        with open(npz_path, "wb") as fh:
            fh.write(bytes(raw))
        os.utime(npz_path, ns=(st.st_atime_ns, st.st_mtime_ns))
        st2 = os.stat(npz_path)
        ok("G5 前提：改写后 size 与 mtime_ns 完全没变（只看 stat 看不出差别）",
           st2.st_size == st.st_size and st2.st_mtime_ns == st.st_mtime_ns)
        changed = PG.diff(before, deep=True)
        ok("G6 头部被改 + mtime 回填，仍被判为「动过」（证明前 4KB 哈希真有牙齿）",
           key in changed, str([c for c in changed if c.startswith("glob:")]))

        before2 = PG.snapshot(deep=True)
        os.remove(npz_path)
        changed2 = PG.diff(before2, deep=True)
        ok("G7 npz 被删除（从有到无）也会被抓", key in changed2, str(changed2[:4]))
        ok("G8 删除后计数键归零（不是「安静地没有这个键」）",
           PG.snapshot(deep=True).get("glob:factor_ts/*.npz#count") == 0)
    finally:
        PG.PROD_DATA, PG.PROD_DB = saved_data, saved_db


# 「-shm mtime 变了算不算写了库」这条口径必须可判定，否则下次审计又要从头吵一遍。
# 判据 = 三条必备要素齐备 + 明写 -shm 不算 + 不许出现「-shm 变化即写入」的说法。
_BASIS_MUST_HAVE = ("mtime", "-wal", "行数", "-shm", "不算")


def _basis_is_sound(text: str) -> bool:
    """审计口径文本是否说清了「只认三条 + -shm 不算」。

    检查三件事，缺一即判红：
      1. 三条必备要素齐备（主库 mtime / -wal 字节数 / 表行数）；
      2. 明写 `-shm` 且明写「不算」；
      3. 不存在把 `-shm` 反过来当写入证据的表述（防"润色"成相反口径）。
    """
    if not isinstance(text, str) or not text:
        return False
    if not all(tok in text for tok in _BASIS_MUST_HAVE):
        return False
    return "-shm 的 mtime 变化就算写入" not in text \
        and "-shm 变化即写入" not in text


# 边界要素：必须写明「全绿 ≠ 数据安全」+「谁在守 stock_daily/factor_panel」+「盲区」。
# 只用三个短 token，不锁整句 —— 措辞可改，语义不可丢。
_BASIS_BLIND_SPOT_MUST_HAVE = (
    "不等于生产数据安全",
    "io_bindings",
    "stock_daily",
    "factor_panel",
    "盲区",
)


def _basis_states_blind_spot(text: str) -> bool:
    """口径是否写明「prod_guard 全绿 ≠ 生产数据安全」这条边界。

    为什么必须写：`_ledger_snapshot()` 只查 ledger 两张表，`stock_daily` /
    `factor_panel` 被测试写穿它**看不见**（行数可不变、值变了）。11-19 那次
    `panel_cache` 被覆盖成 132 字节，`prod_guard` 当时全绿。若口径只写「只认三条」
    而不写「哪些表它根本看不见」，绿灯就会被读成数据安全证明。

    判据：五个语义 token 齐备，且**不许**出现「全绿就是数据安全」这种反向断言。
    """
    if not isinstance(text, str) or not text:
        return False
    if not all(tok in text for tok in _BASIS_BLIND_SPOT_MUST_HAVE):
        return False
    return "全绿就是生产数据安全" not in text \
        and "全绿等于生产数据安全" not in text


def _basis_without_blind_spot(text: str) -> str:
    """把口径里「边界」那一段切掉，用于证明 H4 的判据有牙齿（变异体）。"""
    return text.split("边界")[0] if isinstance(text, str) else ""


def case_prod_guard_audit_basis() -> None:
    """[H] `snapshot()` 的输出必须自带「什么才算写了生产库」的口径。

    背景：审计时 `data/sequoia_v2.db-shm` 的 mtime 变了，差点被当成「测试偷写了
    生产库」。WAL 模式下即使 `mode=ro` 只读打开也会 mmap `-shm`，所以这条信号
    恒真、零信息量。判据写死在 `prod_guard.AUDIT_BASIS`，并随快照输出带出，
    免得下次有人只读快照输出就又喊一次事故。

    本组五条：
      H1 口径文本本身说清了「只认三条 + -shm 不算」（`_basis_is_sound`）；
      H2 快照（deep / 非 deep）都带这个常量键，且**永远不会出现在 diff 里**
         （它不是状态，是判据；出现在 diff 里说明被误当成受监视项）；
      H3 元测试：把口径改宽（删掉「-shm 不算」/ 反过来认它为证据）→ H1 必判红；
      H4 口径自带边界：**全绿 ≠ 生产数据安全**，`stock_daily`/`factor_panel`/
         `panel_cache` 的保护靠 `io_bindings` 的 swap + fail-closed，不靠本模块
         （`_ledger_snapshot()` 只查 ledger 两张表，行数不变值变就看不见）；
      H4b 元测试：切掉「边界」那一段 → H4 必判红。
    """
    print("\n[H] 审计口径：写死「三条才算写了生产库」，-shm mtime 变化不算")
    import prod_guard as PG

    ok("H1 AUDIT_BASIS 说清了「只认三条（主库 mtime / -wal 字节数 / 表行数）+ -shm 不算」",
       _basis_is_sound(PG.AUDIT_BASIS), PG.AUDIT_BASIS)

    deep_snap = PG.snapshot(deep=True)
    shallow_snap = PG.snapshot(deep=False)
    ok("H2a deep 与非 deep 快照都带 __auditBasis__（口径不因口径宽窄丢失）",
       deep_snap.get("__auditBasis__") == PG.AUDIT_BASIS
       and shallow_snap.get("__auditBasis__") == PG.AUDIT_BASIS)
    ok("H2b 该键是常量、不参与 diff（连拍两次快照，diff 必须为空）",
       PG.diff(deep_snap, deep=True) == [] and PG.diff(shallow_snap, deep=False) == [],
       str(PG.diff(deep_snap, deep=True)[:4]))

    widened = PG.AUDIT_BASIS + "另外 -shm 的 mtime 变化就算写入。"
    dropped = PG.AUDIT_BASIS.replace("-shm", "xxx")
    ok("H3 元测试：删掉「-shm 不算」这一句 → 判红",
       not _basis_is_sound(dropped), dropped[:40] + "…")
    ok("H3b 元测试：反过来把 -shm 认成写入证据 → 判红",
       not _basis_is_sound(widened), widened[:40] + "…")
    ok("H3c 元测试：空串/None → 判红（不是「查不到就算过」）",
       not _basis_is_sound("") and not _basis_is_sound(None))                      # type: ignore[arg-type]

    # H4：口径必须自带「边界」——全绿 ≠ 生产数据安全。
    # 11-19 那次 panel_cache 被覆盖成 132 字节，prod_guard 当时全绿；若口径里只写
    # 「只认三条」而不写「哪些表它根本看不见」，读者会把绿灯当成数据安全证明。
    ok("H4 AUDIT_BASIS 写明边界：全绿 ≠ 数据安全，stock_daily/factor_panel 靠 io_bindings 而非本模块",
       _basis_states_blind_spot(PG.AUDIT_BASIS), PG.AUDIT_BASIS[-120:])
    ok("H4b 元测试：删掉边界那一句（只剩「只认三条」）→ 判红",
       not _basis_states_blind_spot(_basis_without_blind_spot(PG.AUDIT_BASIS)))



def main() -> int:
    import time
    t0 = time.time()
    tmp = tempfile.mkdtemp(prefix="io_bindings_failclosed_")
    print("=" * 72)
    print("T12 缺口 1 / fail-closed 单测（纯单元，零写盘，不碰真实 data/）")
    print("=" * 72)
    try:
        case_inplace_fail_closed(tmp)
        case_escape_hatch(tmp)
        case_positive_isolation(tmp)
        case_relative_default(tmp)
        case_cli_binding_source_guard()
        case_prod_guard_npz(tmp)
        case_prod_guard_audit_basis()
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
