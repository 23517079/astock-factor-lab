#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_stale_done.py — 「早上跑过一次，晚上真数据进不来」的回归测试

病根（2026-11-24 真实事故）
--------------------------
`rebuild_daily.py --incremental` 的断点续传按 `runDate`（自然日）分桶。
当天早上跑了一次（当时 baostock 还没发布当日行情，抓到的最新一根是昨天），
5030 只照样全部记进 `done`；晚上真数据出来后重跑，整批被当成「今日已完成」跳过，
`updated=0`，而进度徽标显示 100% —— **静默漏数，且比没跑更误导**。

修法：`drop_stale_done()` 用 `travel tasks` 反证。`plan_incremental()` 已经把库里
已达 end_date 的票放进 skipped，所以能出现在 tasks 里就说明库内 MAX(date) 还没到，
这种票哪怕 done 里有也必须重抓。

必须同时守住的反例（否则会造成更严重的额度灾难）
------------------------------------------------
**跑完之后 tasks 为空 → done 一个都不许剔除。**
若这一条不成立，调度器每天重跑一次就会把 5030 只全部重抓，一天额度（3 万）当场耗尽。
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import rebuild_daily as RD  # noqa: E402

PASS = 0
FAIL = 0
FAILS = []


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append("%s%s" % (name, (" — " + str(extra)) if extra != "" else ""))


def tasks(*syms):
    return [{"symbol": s} for s in syms]


def main():
    # G1 核心场景：早上误记的票，晚上必须被剔除并重抓
    got, stale = RD.drop_stale_done({"000001", "000002", "000003"},
                                    tasks("000001", "000002"), "2026-11-24")
    check("G1 相交的票被剔除", got == {"000003"}, got)
    check("G1 stale 集合正确", stale == {"000001", "000002"}, stale)

    # G2 不相交：done 原样保留（已完成的票不该被重抓）
    got, stale = RD.drop_stale_done({"000009"}, tasks("000001"), "2026-11-24")
    check("G2 不相交时 done 不变", got == {"000009"}, got)
    check("G2 stale 为空", stale == set(), stale)

    # G3 反例（最关键）：跑完之后 tasks 为空，done 必须完整保留
    done_all = {str(100000 + i) for i in range(50)}
    got, stale = RD.drop_stale_done(done_all, [], "2026-11-24")
    check("G3 tasks 为空时 done 一只都不剔除", got == done_all,
          "剔除后剩 %d / 原 %d" % (len(got), len(done_all)))
    check("G3 tasks 为空时 stale 为空", stale == set(), stale)

    # G4 空 done：不炸、不产生 stale
    got, stale = RD.drop_stale_done([], tasks("000001"), "2026-11-24")
    check("G4 done 为空时返回空集", got == set(), got)
    check("G4 done 为空时 stale 为空", stale == set(), stale)

    # G5 None / 非集合输入：生产上 progress 字段可能是 null
    got, stale = RD.drop_stale_done(None, tasks("000001"), "2026-11-24")
    check("G5 done=None 不抛错", got == set() and stale == set(), (got, stale))

    # G6 数字型票号（旧 progress 可能存 int）统一按字符串比较
    got, stale = RD.drop_stale_done({1, 2}, tasks("1"), "2026-11-24")
    check("G6 int 票号按字符串匹配被剔除", got == {"2"}, got)
    check("G6 int 票号 stale 记录为字符串", stale == {"1"}, stale)

    # G7 emit 被调用了一次且文案带数量与日期
    msgs = []
    RD.drop_stale_done({"000001"}, tasks("000001"), "2026-11-24", emit=msgs.append)
    check("G7 剔除时 emit 调用一次", len(msgs) == 1, msgs)
    check("G7 文案含数量与日期",
          len(msgs) == 1 and "1 只" in msgs[0] and "2026-11-24" in msgs[0], msgs)

    # G8 没有剔除时不该产生噪音日志
    msgs = []
    RD.drop_stale_done({"000009"}, tasks("000001"), "2026-11-24", emit=msgs.append)
    check("G8 无剔除时不输出日志", msgs == [], msgs)

    # G9 生产事故的完整复现：5030 只全被误记，全部都需要重抓
    all_syms = ["%06d" % i for i in range(1, 101)]
    got, stale = RD.drop_stale_done(set(all_syms), tasks(*all_syms), "2026-11-24")
    check("G9 整批误记时整批重抓", got == set() and len(stale) == 100,
          "剩 %d / stale %d" % (len(got), len(stale)))

    # G10 幂等：连续调用两次结果一致（不能越剔越少）
    d1, _ = RD.drop_stale_done({"a", "b"}, tasks("a"), "2026-11-24")
    d2, _ = RD.drop_stale_done(d1, tasks("a"), "2026-11-24")
    check("G10 连续调用幂等", d1 == d2 == {"b"}, (d1, d2))

    print("\nstale-done: %d pass / %d fail" % (PASS, FAIL))
    if FAIL:
        print("FAILS:")
        for f in FAILS:
            print("  - " + f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
