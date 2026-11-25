#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_sync_retry_after_failure.py — 增量失败/超时后必须允许当天续跑

2026-11-25 真实事故：baostock 全量跑到 4600/5030 被 150 分钟超时截断。
旧实现连「超时/rc≠0」也写 `last_sync_date=today`，于是：
  · `_tick` 判定今天已跑过 → 永不再试；
  · 页面挂「增量疑似中断（199 分钟无进展）」；
  · last_sync_ok=false → 因子门禁拦住，因子面板停在 11-24。
一个半途失败被当成「已完成」，比没跑更坏。

修法三条，本测试逐条钉死：
  1) 超时/失败不写 last_sync_date（保留旧值，让断点续跑能救回来）；
  2) 冷却 _sync_backoff：失败后 15 分钟内不重试（否则每 30 秒撞一次 baostock）；
  3) SYNC_TIMEOUT 240 分钟 ≥ 全市场实测 165 分钟，留足余量。

元测试：把 `_record_sync_done` 恢复成「无条件写 last_sync_date」，
第 1 组必须判红；把超时改回 150 分钟，第 3 组必须判红。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import scheduler as S  # noqa: E402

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


def make_sched(tmpdir):
    cfg = os.path.join(tmpdir, "cfg.json")
    state = os.path.join(tmpdir, "state.json")
    with open(cfg, "w", encoding="utf-8") as f:
        f.write("{}")
    with open(state, "w", encoding="utf-8") as f:
        f.write("{}")
    sc = S.Scheduler(cfg_path=cfg)
    sc.state_path = state
    # Scheduler._save_state 用的是模块级 STATE_PATH，测试里改成临时文件，
    # 绝不碰生产 data/scheduler_state.json
    old = S.STATE_PATH
    S.STATE_PATH = state
    sc.state = {"last_sync_date": "2026-11-24"}
    return sc, old


def main():
    old_state_path = S.STATE_PATH
    with tempfile.TemporaryDirectory() as td:
        sc, _ = make_sched(td)
        try:
            # ── 1. 成功才写 last_sync_date，失败不写 ──
            sc.state = {"last_sync_date": "2026-11-24"}
            sc._record_sync_done(ok=False, tail="timeout", t0=0)
            check("G1 失败后 last_sync_date 保持旧值（可被续跑）",
                  sc.state.get("last_sync_date") == "2026-11-24",
                  sc.state.get("last_sync_date"))
            check("G1 失败仍记录 last_sync_ok=false", sc.state.get("last_sync_ok") is False,
                  sc.state.get("last_sync_ok"))
            check("G1 失败仍记录时间戳（供冷却判据用）", bool(sc.state.get("last_sync_at")),
                  sc.state.get("last_sync_at"))

            sc.state = {"last_sync_date": "2026-11-24"}
            sc._record_sync_done(ok=True, tail="ok", t0=0)
            check("G1 成功时 last_sync_date 更新为今天",
                  sc.state.get("last_sync_date") == S._today(),
                  sc.state.get("last_sync_date"))
            check("G1 成功时 last_sync_ok=true", sc.state.get("last_sync_ok") is True,
                  sc.state.get("last_sync_ok"))

            # ── 2. 冷却：失败后 15 分钟内不重试，过了就放行 ──
            now = datetime.now()
            sc.state = {"last_sync_ok": False,
                        "last_sync_at": (now - timedelta(minutes=3)).isoformat()}
            check("G2 失败后 3 分钟仍在冷却", sc._sync_backoff(now) is True,
                  "应返回 True（拦住重试）")
            sc.state["last_sync_at"] = (now - timedelta(minutes=14)).isoformat()
            check("G2 失败后 14 分钟仍在冷却", sc._sync_backoff(now) is True)
            sc.state["last_sync_at"] = (now - timedelta(minutes=16)).isoformat()
            check("G2 失败后 16 分钟放行续跑", sc._sync_backoff(now) is False,
                  "应返回 False（允许重试）")
            sc.state = {"last_sync_ok": True,
                        "last_sync_at": now.isoformat()}
            check("G2 成功后不进入冷却", sc._sync_backoff(now) is False)
            sc.state = {"last_sync_ok": False, "last_sync_at": "not-a-time"}
            check("G2 坏时间戳不误锁死", sc._sync_backoff(now) is False)
            sc.state = {"last_sync_ok": False}
            check("G2 无时间戳不误锁死", sc._sync_backoff(now) is False)

            # ── 3. 超时常量必须覆盖全市场实测 ──
            minutes = S.SYNC_TIMEOUT / 60
            check("G3 超时上限 ≥ 200 分钟（11-25 实测全量需约 165 分钟）",
                  minutes >= 200, "%.0f 分钟" % minutes)
            check("G3 超时上限 ≤ 300 分钟（仍要有上限防卡死）",
                  minutes <= 300, "%.0f 分钟" % minutes)

            # ── 4. 关键源码门禁：异常分支不许写 last_sync_date ──
            import inspect
            src = inspect.getsource(S.Scheduler.run_sync)
            check("G4 run_sync 异常分支不再无条件标记今天已完成",
                  src.count('self.state["last_sync_date"] = _today()') == 0,
                  "还剩 %d 处" % src.count('self.state["last_sync_date"] = _today()'))
        finally:
            S.STATE_PATH = old_state_path

    print("\nsync-retry: %d pass / %d fail" % (PASS, FAIL))
    if FAIL:
        print("FAILS:")
        for f in FAILS:
            print("  - " + f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
