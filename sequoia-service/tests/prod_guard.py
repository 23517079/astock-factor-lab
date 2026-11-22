#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/prod_guard.py — 「测试有没有偷偷写生产 `data/`」的统一断言。

为什么需要它
-----------
2026-11-16 真实发生过一次：一个「只重定向了 `FACTOR_RUN_PATH`」的测试跑了
`run_factor_pipeline`，`factor_ts` 那一路用的是**生产目录**，于是在
`data/factor_ts/` 里落了一份合法但空心的 `meta.json`（24 个因子全部
`suspect`、0 个 npz）。危害不是「数据被改坏」，而是下次 `ensure()` 可能
认为「已初始化」而跳过重建。

2026-11-19 又发生一次更严重的：探针 `run_pipeline(db=<临时库>)` 只隔离了
JSON 产物，panel_cache 写盘路径绑的是模块全局 `CACHE_DIR`（生产目录），
24 个生产 npy 被临时库的小样本写成 (1,1) 零数组；同一次事故里合成决策还
穿进了生产 `decision_ledger`。旧 prod_guard 只快照 `data/*.json`，
**看不见 SQLite 账本，也看不见 panel_cache**，所以全绿也拦不住。

T12 复验补漏（缺口 4）：旧口径只盯 `factor_ts/meta.json`，**看不见 `factor_ts/*.npz`
本身**。于是「meta.json 一字未改，但 24 个 npz 被临时库的小样本覆盖」这种事照样全绿 ——
而这正是 2026-11-19 事故的表现形态（meta 的 sig 还是旧的，npz 已经变成 (1,1)）。
现在按 glob 把每个 npz 单独纳入快照，值 = (mtime_ns, size, 前 4KB 的 sha256)。

2026-11-19 升级：快照现在默认包含
  * `data/*.json` + factor_ts 目录（原有，mtime_ns + size）；
  * `data/factor_ts/*.npz`（T12 缺口 4 新增，见上）；
  * `data/panel_cache/`：meta.sig + meta.json 的 sha256 + 每个 npy 的 shape/size
    （按**值**比对，不是只看 mtime —— 形状退化成 (1,1) 这样的静默损坏必须被抓）；
  * `data/sequoia_v2.db` 的 decision_ledger / outcome_ledger：行数 + 行内容哈希
    （只读连接，绝不写库）。

用法（会跑 pipeline / 写缓存的测试统一这么写）
------------------------------------------------
    import prod_guard

    before = prod_guard.snapshot()
    ...         # 跑测试
    changed = prod_guard.diff(before)
    ok("生产 data/ 一个字节都没被写", not changed, str(changed))

若个别测试确实**有意**重建生产缓存（`panel_cache.py --build-all`，需 84 分钟），
可用 `snapshot(deep=False)` 退回旧的「只看 JSON」口径，避免假红。

审计口径：什么才算「写了生产库」（2026-11 追加，`AUDIT_BASIS`）
---------------------------------------------------------------
有一次审计里 `data/sequoia_v2.db-shm` 的 mtime 变了（22:32:21），据此差点被当成
「测试偷写了生产库」。它不是。SQLite 的 WAL 模式下，**即使以 `mode=ro` 只读打开**，
连接也要 mmap `-shm`（WAL 索引）来做读快照 —— 任何只读连接、包括本模块自己的
`_ledger_snapshot()` 和每次 `snapshot()`，都会刷新它的 mtime。于是「只要有护栏在跑，
`-shm` 的 mtime 就一定在动」，这条信号恒真、零信息量。

正确做法是**把审计口径写死，而不是去改连接参数**。试过换
`file:...?immutable=1`，它确实能不动 `-shm`，但代价是：8791 服务在跑、
scheduler 15:40 会写库，`immutable=1` 在有并发写者时会给出**不可解释的错数**
（读到过期页甚至损坏），拿「可解释的噪声」换「不可解释的错数」不划算。

所以 —— **data 写审计只认三条**（其余一律不算）：

  1. 主库 `data/sequoia_v2.db` 的文件 mtime；
  2. `data/sequoia_v2.db-wal` 的**字节数**（写入必然先落 WAL，commit 后 checkpoint
     才回主库；主库 mtime 未变但 `-wal` 长出字节 = 有人写了还没 checkpoint）；
  3. 关键表的**行数**（`decision_ledger` / `outcome_ledger`）。

**`data/sequoia_v2.db-shm` 的 mtime 变化不算写入证据。** 它只反映「有连接读过」。
下次看到 `-shm` 变了，先查上面三条；三条都没动就是没写。

这三条里，③（表行数，另加行内容哈希）由本模块**自动**逐次比对；①②（主库 mtime、
`-wal` 字节数）是**人工复核**口径，**刻意不进 `diff()`** —— 8791 服务与 scheduler
会合法写库，把这两项放进逐次比对只会变成常态化假红，护栏随即被注释掉。

边界：prod_guard 全绿 ≠ 生产数据安全
-----------------------------------
本模块是**事后探测**，不是拦截，而且有明显盲区：`_ledger_snapshot()` 只查
`decision_ledger` / `outcome_ledger`。**`stock_daily` / `factor_panel` 被测试写穿，
本模块看不见**（行数可以不变、值变了）。为什么不把它们放进逐次比对？这两张表有
**合法写入**（scheduler 15:40 写 `stock_daily`、pipeline 写 `factor_panel`），放进去
必然常态假红 —— 一个天天喊狼来了的护栏等于没有。

所以口径要记牢：**`stock_daily` / `factor_panel` / `panel_cache` 的保护靠的是
`io_bindings` 的 swap + fail-closed（就地隔离直接抛错），不是 `prod_guard`。**
11-19 那次 `panel_cache` 被覆盖成 132 字节，`prod_guard` 当时也是全绿 —— 它就是
这类问题的盲区，别再让人以为「prod_guard 全绿 = 生产数据安全」。

这句话也随 `snapshot()` 的返回值一起带出（键 `__auditBasis__`），免得有人
只看快照输出、看不到本段说明就又喊一次事故。
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import sqlite3
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_DATA = os.path.join(HERE, "data")

# 生产 `data/` 下「pipeline / 因子链会写」的产物清单（相对 `data/`）
WATCHED: Tuple[str, ...] = (
    "factor_run.json",
    "factor_run.lock",
    "factor_score.json",
    "factor_api.json",
    "factor_rolling.json",
    "factor_eval.json",
    "factor_segments.json",       # 历史条目（旧命名，保留兼容）
    "segment_ic.json",            # EFA.SEG 真实产物（2026-11-19 补齐：旧 watch 名不符，写入曾隐身）
    "picks_recent.json",
    "panel_rebuild.json",
    "scheduler_state.json",
    os.path.join("factor_ts", "meta.json"),
)

CACHE_REL = "panel_cache"
PROD_DB = os.path.join(PROD_DATA, "sequoia_v2.db")
LEDGER_TABLES: Tuple[str, ...] = ("decision_ledger", "outcome_ledger")

# 需要按 glob 逐个文件快照的目录（T12 缺口 4）。`WATCHED` 里只有
# `factor_ts/meta.json` 一项，npz 本体不在其中 —— 见模块 docstring。
GLOBS: Tuple[str, ...] = (os.path.join("factor_ts", "*.npz"),)
# 每个 npz 只哈希前 4KB（成本取捨，见 `_npz_sig`）。
NPZ_HEAD_BYTES = 4096

# 「什么才算写了生产库」的口径，逐字进 `snapshot()` 输出（键 `__auditBasis__`）。
# 详细来龙去脉见模块 docstring 的「审计口径」一节。**改这句等于改判据**，
# 不要为了少一次假红而把它改宽。
AUDIT_BASIS: str = (
    "data 写审计只认三条：①主库 data/sequoia_v2.db 的文件 mtime；"
    "②data/sequoia_v2.db-wal 的字节数；③关键表（decision_ledger/outcome_ledger）的行数。"
    "⚠️ sequoia_v2.db-shm 的 mtime 变化不算写入证据 —— "
    "WAL 模式即使以 mode=ro 只读打开也会 mmap 它，任何只读连接都会刷新其 mtime。"
    "（本快照自动覆盖 ③，并额外比对行内容哈希；①② 是人工复核口径，刻意不进 diff —— "
    "8791 服务与 scheduler 会合法写库，把它们放进逐次比对只会变成常态化假红。）"
    "⚠️ 边界：prod_guard **全绿不等于生产数据安全**，它只是事后探测、不是拦截；"
    "stock_daily / factor_panel / panel_cache 的**保护**靠 io_bindings 的 swap + fail-closed"
    "（就地隔离直接抛错），不靠本模块 —— 11-19 那次 panel_cache 被覆盖成 132 字节，"
    "prod_guard 当时全绿，那就是它的盲区形态。"
)


def _stat_sig(path: str) -> Optional[Tuple[int, int]]:
    """文件的 (mtime_ns, size)；不存在返回 None（「从无到有」也算变化）。"""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (int(info.st_mtime_ns), int(info.st_size))


def _sha256_file(path: str) -> Optional[str]:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _npy_shape(path: str) -> Optional[Tuple[int, ...]]:
    """只读 npy 头拿 shape（mmap 不读数据，O(1)）。损坏/非 npy → None。"""
    try:
        import numpy as np
        arr = np.load(path, mmap_mode="r", allow_pickle=False)
        shape = tuple(int(x) for x in arr.shape)
        del arr
        return shape
    except Exception:                                    # noqa: BLE001 — 快照不该抛
        return None


def _cache_snapshot() -> Dict[str, Any]:
    """panel_cache 的按值快照：meta.sig + meta 字节哈希 + 每个 npy 的 shape/size。"""
    cache_dir = os.path.join(PROD_DATA, CACHE_REL)
    out: Dict[str, Any] = {}
    if not os.path.isdir(cache_dir):
        out["__cache_dir__"] = None
        return out
    meta_path = os.path.join(cache_dir, "meta.json")
    meta_bytes_hash = _sha256_file(meta_path)
    sig: Optional[str] = None
    try:
        with open(meta_path, encoding="utf-8") as fh:
            sig = str(json.load(fh).get("sig") or "") or None
    except (OSError, ValueError):
        pass
    out["meta.sig"] = sig
    out["meta.sha256"] = meta_bytes_hash
    for name in sorted(os.listdir(cache_dir)):
        if not name.endswith(".npy"):
            continue
        path = os.path.join(cache_dir, name)
        try:
            size = int(os.stat(path).st_size)
        except OSError:
            size = -1
        out["npy:" + name] = (_npy_shape(path), size)
    return out


def _npz_sig(path: str) -> Optional[Tuple[int, int, str]]:
    """单个 npz 的 (mtime_ns, size, 前 4KB 的 sha256)；不存在/读失败 → None。

    ⚠️ 这是**成本取捨，不是全字节校验**：`factor_ts` 下单个 npz 可达数十 MB，
    24 个因子每次快照都全量哈希意味着每次要读几百 MB —— 护栏本身会变成测试耗时
    的主因，结果是被注释掉。改为：
      * size 精确比对（能抓「长度变了」）；
      * 前 4KB 哈希（npz 是 zip：local file header、压缩方式、mtime、文件名字段全在
        头部；且「被写成 (1,1) 零数组」这类退化必然同时改变 size 和头部字节）；
      * mtime_ns（兜住「等长等头、中段被改」——那种写盘一定刷新 mtime）。

    残留盲区（明确声明，不假装无懈可击）：若有人先 `os.utime` 回填 mtime，再原地
    改写中段数据、且保持 size 与前 4KB 完全一致 —— 本快照抓不到。
    """
    try:
        info = os.stat(path)
        with open(path, "rb") as fh:
            head = fh.read(NPZ_HEAD_BYTES)
    except OSError:
        return None
    digest = hashlib.sha256(head).hexdigest()
    return (int(info.st_mtime_ns), int(info.st_size), digest)


def _glob_snapshot() -> Dict[str, Any]:
    """按 `GLOBS` 逐个文件拍快照（键前缀 `glob:`，路径相对 `PROD_DATA`，用 `/`）。

    目录不存在或无匹配时只落一个计数键 —— 这样「从无到有」与「从有到无」都能被
    `diff` 的键集合差捕获，而不是两边都安静地没有这个键。
    """
    out: Dict[str, Any] = {}
    for pattern in GLOBS:
        matched = sorted(glob.glob(os.path.join(PROD_DATA, pattern)))
        for path in matched:
            rel = os.path.relpath(path, PROD_DATA).replace(os.sep, "/")
            out["glob:" + rel] = _npz_sig(path)
        out["glob:%s#count" % pattern.replace(os.sep, "/")] = len(matched)
    return out


def _ledger_snapshot() -> Dict[str, Any]:
    """账本表的只读快照：每张表 (行数, 行内容 sha256)。表不存在 → None。

    这里用 `mode=ro` 只读连接。**注意它必然触碰 `-shm`**（WAL 索引要 mmap 才能
    读快照），所以「跑过一次 snapshot 后 `-shm` 的 mtime 变了」是本函数的正常
    副作用、不是写入证据 —— 判据见模块级 `AUDIT_BASIS` 与 docstring 的「审计口径」节。
    """
    out: Dict[str, Any] = {}
    if not os.path.isfile(PROD_DB):
        out["__db__"] = None
        return out
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % PROD_DB.replace("\\", "/"),
                               uri=True, timeout=10)
        for table in LEDGER_TABLES:
            try:
                rows = conn.execute("SELECT * FROM %s ORDER BY rowid" % table).fetchall()
                digest = hashlib.sha256(repr(rows).encode("utf-8", "replace")).hexdigest()
                out[table] = (len(rows), digest)
            except sqlite3.OperationalError:
                out[table] = None
    except sqlite3.Error:
        out["__db_err__"] = True
    finally:
        if conn is not None:
            conn.close()
    return out


def snapshot(paths: Optional[Iterable[str]] = None,
             deep: bool = True) -> Dict[str, Any]:
    """给生产产物拍一次快照。

    Args:
        paths: 相对 `data/` 的路径清单；None 用 `WATCHED`。
        deep: True（默认）额外纳入 panel_cache 按值快照、`factor_ts/*.npz` 逐个
              快照与账本表；False 退回旧口径（只看 JSON mtime/size）。

    Returns:
        {键: 快照值}。JSON 项的值是 (mtime_ns, size) 或 None；deep 项的值见
        `_cache_snapshot` / `_ledger_snapshot`。「从无到有」也算变化。
        另有一个**常量键** `__auditBasis__`（值 = `AUDIT_BASIS`）：两边快照取值
        相同，永远不会出现在 `diff()` 里，唯一作用是把「什么才算写了生产库」的
        口径原样带进快照输出（免得有人只看输出、看到 `-shm` mtime 变了就喊事故）。
    """
    out: Dict[str, Any] = {"__auditBasis__": AUDIT_BASIS}
    for rel in (paths if paths is not None else WATCHED):
        full = os.path.join(PROD_DATA, rel)
        if os.path.isdir(full):
            for root, _dirs, files in os.walk(full):
                for name in files:
                    item = os.path.join(root, name)
                    out[os.path.relpath(item, PROD_DATA)] = _stat_sig(item)
            out[rel + os.sep] = _stat_sig(full)          # 目录本身也记一笔
            continue
        out[rel] = _stat_sig(full)
    if deep:
        cache = _cache_snapshot()
        for key, value in cache.items():
            out["panel_cache/" + key] = value
        for key, value in _glob_snapshot().items():
            out[key] = value
        ledger = _ledger_snapshot()
        for key, value in ledger.items():
            out["ledger/" + key] = value
    return out


def diff(before: Dict[str, Any],
         paths: Optional[Iterable[str]] = None,
         deep: bool = True) -> List[str]:
    """对比两次快照，返回**所有变化项**（新增 / 被改 / 被删）。空列表 = 没被碰过。"""
    after = snapshot(paths, deep=deep)
    changed: List[str] = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            changed.append(key)
    return changed


def assert_untouched(before: Dict[str, Any],
                     paths: Optional[Iterable[str]] = None,
                     deep: bool = True) -> None:
    """`diff()` 的断言版：有任何变化就 `AssertionError`（失败信息带路径）。

    适合放在测试的 `finally` 里当护栏——即使用例本身因为别的原因挂了，
    也能顺手报出「你还写了生产文件 / 生产账本 / 生产缓存」这个更严重的问题。
    """
    changed = diff(before, paths, deep=deep)
    if changed:
        raise AssertionError(
            "生产 data/ 被测试写过（这些文件/表/缓存不该变）：%s" % ", ".join(changed))


if __name__ == "__main__":                                   # 手动体检用
    snap = snapshot()
    print("口径（AUDIT_BASIS）：")
    print("  " + snap.pop("__auditBasis__"))
    print("")
    for key, val in sorted(snap.items()):
        print("%-42s %s" % (key, val))
    sys.exit(0)
