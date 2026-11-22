#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""io_bindings — 把一次因子任务的所有落盘路径绑到 `db` 同级目录（穿库隔离统一实现）。

从 `run_factor_pipeline.py` 抽出，供各模块的**独立 CLI**（factor_ts / factor_score /
rolling_eval / export_factor_api / run_factor_pipeline）复用，避免复制粘贴四份。

病根
----
pipeline / 各 CLI 过去只有 sqlite 主库用了形参 `db`，其余写盘点（factor_run.json、
factor_ts 目录、panel_cache、rolling/score/export 产物）各绑「模块常量 / 环境变量」
默认值，全部指向生产 `data/`。任何「只改 db」的探针都会把产物穿进生产目录，且写出
来的文件格式完全合法 —— 事后极难发现。2026-11-19 就因此把 24 个生产 npy 写坏成
(1,1) 零数组，同轮的合成决策还穿进了生产 decision_ledger。

三条不变式
----------
  1) 真机 `db == 生产库` → 绑定为空，生产行为逐字节不变；
  2) 调用方已显式把某路径指到非生产（如测试的 _isolate）→ 尊重，不覆盖；
  3) 覆盖所有写盘点：factor_run / lock / factor_ts / rebuild / eval /
     panel_cache / rolling / score / export(seg) / 账本（账本单独按 db 走）。

fail-closed
-----------
若传入的 `db` 本身落在生产 `data/` 里（`dirname(db) == 生产 data/`），则「绑到 db
同级目录」等于绑回生产原路径 —— 隔离形同虚设。这种情况**直接抛 RuntimeError**，
绝不静默通过。极少数确实要「就地重建」的场景，用环境变量
`SEQUOIA_ALLOW_INPLACE_ISOLATION=1` 显式放行。

⚠️ `run_io_bindings` 是**纯计算**函数（只构建 swaps 列表；唯一的副作用是末尾给
panel_cache 设一个 ContextVar），fail-closed 的 raise 发生在任何 swap 被 apply 之前，
因此抛错时进程状态零改变。

⚠️ 延迟导入：模块内的 `import factor_score as FS` 等必须写在函数体内，否则
`factor_score.py → io_bindings → factor_score` 会循环导入。

⚠️ 两个已踩过的坑（T12 缺口 2 复验时发现）：
  1) **相对默认值**：`factor_score.py` / `export_factor_api.py` 的 `EVAL/SEG/OUT`
     写的是相对路径 `"data/factor_eval.json"`。若用 `abspath` 直接比对，结果取决于
     CWD —— 换个工作目录跑就「不认为它是生产默认」，静默不绑定 → 穿库。故
     `_same_path` 对「含目录的相对路径 + basename 相同」也判为生产默认。
  2) **`__main__` 双模块**：`python xxx.py` 时本文件里 `import xxx` 会**再执行一遍**
     该文件，得到的是与 `__main__` **不同的**模块对象；改它的属性对 `__main__` 里的
     代码毫无影响。而 argparse 的 `default=` 在 `add_argument` 时就冻结成生产路径。
     因此各 CLI 的 `--out/--eval/--seg` **不能**靠「bind 后读模块全局」重定向，
     必须显式调 `resolve_out()` 算出目标路径。
"""
from __future__ import annotations

import os
import sys
from typing import Any, Iterable, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
# 生产库的规范路径。CLI 调用 bind_for_db 时默认以它为「生产参照」。
PROD_DB = os.path.join(HERE, "data", "sequoia_v2.db")
# 出厂的「生产 data/」目录。用于识别「模块默认值原封未动」的情形（见 `_is_prod`）。
HERE_DATA = os.path.join(HERE, "data")

ALLOW_INPLACE_ENV = "SEQUOIA_ALLOW_INPLACE_ISOLATION"

# swaps 每项 = (kind, target, old, new)：
#   kind="env"  → target 是环境变量名；old 是原值（可能 None）；
#   kind="attr" → target 是 (module, attr名)；old 是原属性值。
Swaps = List[Tuple[str, Any, Any, str]]


class _Token:
    """bind_for_db 返回的句柄，交给 unbind 还原。"""

    __slots__ = ("swaps", "pc_token")

    def __init__(self, swaps: Swaps, pc_token: Any) -> None:
        self.swaps = swaps
        self.pc_token = pc_token


def _same_path(value: str, prod_path: str) -> bool:
    """判断 `value` 是否就是生产默认路径（容忍相对默认值，不依赖 CWD）。

    两种等价写法：
      * 绝对化后相等 —— `.../sequoia-service/data/factor_eval.json`；
      * **含目录分隔符的相对路径**且 basename 相同 —— `"data/factor_eval.json"`
        （这正是 factor_score / export_factor_api 的默认值写法）。

    刻意不接受裸文件名（如 `"factor_score.json"`）：那更像调用方自己指定的输出
    位置，按不变式 2 应当尊重，不做重定向。
    """
    if value is None:
        return False
    if os.path.abspath(value) == os.path.abspath(prod_path):
        return True
    return (not os.path.isabs(value)) and os.path.dirname(value) != "" \
        and os.path.basename(value) == os.path.basename(prod_path)


def _is_prod(value: Optional[str], prod_path: str) -> bool:
    """`None`（未设置）或等于生产默认值，都视为「当前指向生产」。"""
    return value is None or _same_path(value, prod_path)


def _prod_db_abs(prod_db: Optional[str]) -> str:
    return os.path.abspath(PROD_DB if prod_db is None else prod_db)


def _reject_inplace(new: str, prod: str, db_dir: str) -> None:
    """db 落在生产 data/ 里 → new 与 prod 相同 → 隔离失效，fail-closed。"""
    if os.environ.get(ALLOW_INPLACE_ENV) == "1":
        return
    if os.path.abspath(new) == os.path.abspath(prod):
        raise RuntimeError(
            "隔离失效：db 位于生产数据目录（%s），产物路径 %s 与生产文件相同。"
            "请把临时库放到 data/ 之外，或显式设置 %s=1 表示你确实要就地写。"
            % (db_dir, new, ALLOW_INPLACE_ENV))


def resolve_out(db: str, prod_path: str, prod_db: Optional[str] = None) -> str:
    """把一个「生产默认路径」换算成本次任务该用的路径（**纯计算**，不写盘）。

    各 CLI 的 `--out/--eval/--seg` 默认值被 argparse 冻结，无法靠改模块全局重定向
    （见模块 docstring 坑 2），因此用本函数显式换算。

    Args:
        db: 本次任务的目标数据库路径。
        prod_path: 该参数当前值（通常是 argparse 解析出来的生产默认）。
        prod_db: 生产参照库路径；None 用 `PROD_DB`。

    Returns:
        真机（`db == 生产库`）或调用方已显式指到别处 → 原样返回 `prod_path`；
        否则 → `dirname(db)` 下的同名文件。

    Raises:
        RuntimeError: `db` 位于生产 data/ 内且未设 `SEQUOIA_ALLOW_INPLACE_ISOLATION=1`。
    """
    if not prod_path:
        return prod_path
    db_abs = os.path.abspath(db)
    prod_db_abs = _prod_db_abs(prod_db)
    if db_abs == prod_db_abs:
        return prod_path                                   # 真机：零改动
    name = os.path.basename(prod_path)
    prod_data = os.path.dirname(prod_db_abs)
    expected_prod = os.path.join(prod_data, name)
    # 与 run_io_bindings 同一口径：既认「由 prod_db 派生的生产目录」，也认出厂
    # 默认值 `HERE/data/<name>`（后者覆盖哨兵场景下模块常量仍是真实生产路径的情形）。
    if not (_same_path(prod_path, expected_prod)
            or _same_path(prod_path, os.path.join(HERE_DATA, name))):
        return prod_path                                   # 调用方显式指定 → 尊重
    db_dir = os.path.dirname(db_abs)
    new = os.path.join(db_dir, name)
    _reject_inplace(new, expected_prod, db_dir)
    return new


def run_io_bindings(db: str, prod_db: Optional[str] = None
                    ) -> Tuple[Swaps, Any]:
    """**纯计算**：返回 (swaps, pc_token)，不应用任何绑定。

    Args:
        db: 本次任务的目标数据库路径。
        prod_db: 「生产参照库」路径；None 用 `PROD_DB`。run_factor_pipeline 会把
            自己的模块常量 `DB` 传进来 —— 这样哨兵测试把 `RP.DB` 指向临时目录时，
            本函数自动把那一处当成「生产」，隔离逻辑可被证伪。

    Returns:
        (swaps, pc_token)。`pc_token` 是 panel_cache ContextVar 的还原令牌。

    Raises:
        RuntimeError: `db` 落在生产 data/ 内（隔离会退回生产路径），且未设
            `SEQUOIA_ALLOW_INPLACE_ISOLATION=1`。抛错前进程状态零改变。
    """
    import export_factor_api as EFA
    import factor_score as FS
    import panel_cache as PC
    import rolling_eval as RE

    prod_db_abs = _prod_db_abs(prod_db)
    db_abs = os.path.abspath(db)
    if db_abs == prod_db_abs:
        return [], None                      # 真机：零改动
    db_dir = os.path.dirname(db_abs)
    # 生产 data/ 从「生产参照库的目录」派生（而非写死 HERE/data）——让哨兵可证伪。
    prod_data = os.path.dirname(prod_db_abs)

    swaps: Swaps = []

    def _is_prod_default(value: Optional[str], prod_name: str) -> bool:
        """该值是否仍指向「生产」——同时认两种生产坐标。

        1) `prod_data/<name>`：由调用方传入的 `prod_db` 派生。哨兵测试把
           `prod_db` 指向临时目录时，这条让隔离逻辑可被证伪；
        2) `HERE/data/<name>`：出厂默认值本身。`rolling_eval.OUT_DEFAULT` 这类
           **绝对**常量写死在真实 `data/` 下，若哨兵场景只认第 1 条，它们就会
           「因为不匹配假生产而静默不绑定」——又是同一类隐身 bug（`factor_score`
           的 `FS.EVAL` 因为恰好是相对路径反而能命中，掩盖了这个洞）。

        两条都只是「更愿意绑定」，方向是 fail-closed 的，不会放松隔离。
        """
        return (_is_prod(value, os.path.join(prod_data, prod_name))
                or _is_prod(value, os.path.join(HERE_DATA, prod_name)))

    def _env(key: str, prod_name: str) -> None:
        prod = os.path.join(prod_data, prod_name)
        old = os.environ.get(key)
        if _is_prod_default(old, prod_name):
            new = os.path.join(db_dir, prod_name)
            _reject_inplace(new, prod, db_dir)   # 抛错在任何 append/apply 之前
            if os.path.abspath(new) == os.path.abspath(prod):
                return                           # 逃生阀放行：目标就是生产原路径，无需 swap
            swaps.append(("env", key, old, new))

    def _attr(mod: Any, attr: str, prod_name: str) -> None:
        prod = os.path.join(prod_data, prod_name)
        old = getattr(mod, attr)
        if _is_prod_default(old, prod_name):
            new = os.path.join(db_dir, prod_name)
            _reject_inplace(new, prod, db_dir)
            if os.path.abspath(new) == os.path.abspath(prod):
                return                           # 同上
            swaps.append(("attr", (mod, attr), old, new))

    _env("FACTOR_RUN_PATH", "factor_run.json")
    _env("FACTOR_RUN_LOCK_PATH", "factor_run.lock")
    _env("FACTOR_TS_DIR", "factor_ts")
    _env("PANEL_REBUILD_PATH", "panel_rebuild.json")
    _env("FACTOR_EVAL_PATH", "factor_eval.json")
    _attr(RE, "OUT_DEFAULT", "factor_rolling.json")
    _attr(FS, "EVAL", "factor_eval.json")
    _attr(FS, "OUT", "factor_score.json")
    _attr(EFA, "EVAL", "factor_eval.json")
    _attr(EFA, "SEG", "segment_ic.json")
    _attr(EFA, "OUT", "factor_api.json")
    # panel_cache 走 ContextVar（见 panel_cache.bind_cache_dir_for_run），不污染全局。
    # 放在所有 _reject_inplace 之后：fail-closed 抛错时这行不会被执行到。
    pc_token = PC.bind_cache_dir_for_run(db)
    return swaps, pc_token


def apply_run_io_bindings(swaps: Swaps) -> None:
    """把 swaps 逐条应用（env / 模块属性）。"""
    for kind, target, _old, new in swaps:
        if kind == "env":
            os.environ[target] = new
        else:
            mod, attr = target
            setattr(mod, attr, new)


def restore_run_io_bindings(swaps: Swaps, pc_token: Any) -> None:
    """还原 swaps（逆序）与 panel_cache ContextVar。`swaps` 允许为 None。"""
    for kind, target, old, _new in reversed(swaps or []):
        if kind == "env":
            if old is None:
                os.environ.pop(target, None)
            else:
                os.environ[target] = old
        else:
            mod, attr = target
            setattr(mod, attr, old)
    import panel_cache as PC
    PC.unbind_cache_dir_for_run(pc_token)


def bind_for_db(db: str, prod_db: Optional[str] = None) -> _Token:
    """高层 API（供各模块 main 用）：计算 + 应用绑定，返回句柄。

    fail-closed 的 RuntimeError 会在 `run_io_bindings` 里抛出，此时尚未 apply，
    进程状态零改变。若 apply 中途异常，先尽力还原再抛。
    """
    swaps, pc_token = run_io_bindings(db, prod_db=prod_db)
    try:
        apply_run_io_bindings(swaps)
    except Exception:
        restore_run_io_bindings(swaps, pc_token)
        raise
    return _Token(swaps, pc_token)


def unbind(token: Optional[_Token]) -> None:
    """还原 `bind_for_db` 做的绑定。token 为 None 时是 no-op。"""
    if token is None:
        return
    restore_run_io_bindings(token.swaps, token.pc_token)


def confirm_prod_write(targets: Iterable[str], prog: str = "",
                       yes: bool = False) -> bool:
    """写生产前的防呆：返回 True = 可以继续，False = 调用方应退出非零。

    `bulk_backfill.py` / `seed_demo.py` / `t03_prod_accept.py` 是**按设计**写生产
    `data/` 的脚本（拉行情、灌演示数据、真机验收），没有 `db` 形参可隔离，也不该有 ——
    所以只能靠"确认"这一层。它们都不是定时任务（定时链路走 `scheduler.py` →
    `run_factor_pipeline.py`），加确认不会影响调度。

    规则：
      * 显式 `--yes` → 放行（并打印目标绝对路径，便于事后对照日志）；
      * 交互终端（stdin 是 tty）→ 放行，但仍把目标路径打到 stderr；
      * 非交互（CI / 管道 / 被别的脚本调起）→ **拒绝**。

    刻意不用 `input()` 做交互确认：非交互环境里 `input()` 会拿到 EOF 抛
    `EOFError`，或者被上游灌一个回车"顺手同意"——两种都比直接拒绝更危险。
    """
    paths = [os.path.abspath(p) for p in targets if p]
    if yes:
        print("[写生产] %s 目标：%s" % (prog or "脚本", ", ".join(paths)),
              file=sys.stderr)
        return True
    try:
        interactive = bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError):
        interactive = False
    if interactive:
        print("[写生产] 目标：%s" % ", ".join(paths), file=sys.stderr)
        return True
    print("拒绝执行：%s 会直接写入生产数据：\n  %s\n"
          "当前是非交互环境，请显式加 --yes 表示你确实要写。"
          % (prog or "本脚本", "\n  ".join(paths)), file=sys.stderr)
    return False
