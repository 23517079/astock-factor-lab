# -*- coding: utf-8 -*-
"""生产库失败批次清理脚本（供 team-lead 执行；软件工程师只提供，未运行）。

背景：2026-11-22 真机阶段 A 因 start 默认值 bug（已修）只抓了每票 1 行，
影子表 stock_daily_adj / stock_daily_raw_new 各 62 行垃圾。本脚本：
  · 先把这份"启动失败作废"批次的审计账本备份到 C 盘 temp 留痕（append-only 纪律：
    不无声抹掉，备份后再删）；
  · 只 DROP 两张有垃圾的影子表；
  · 删 rebuild_progress.json + prod_rebuild_audit.jsonl（本次失败批次）；
  · 保留 bs_quota_prod.json（125 次真实消耗，不能回退）、scheduler_pause_backup.json
    （调度器仍暂停）、scheduler_config.json（enabled=false，保持暂停，不恢复）；
  · 旧表 stock_daily 一字不动；
  · 全程生产库，执行前后复查旧表行数/quota mtime/影子表存在性。

用法：python tools/cleanup_failed_batch.py --yes
      （--yes 是防呆；不带则只打印计划不执行）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from typing import Any, Dict, List

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PROD_DB = os.path.join(ROOT, "data", "sequoia_v2.db")
DATA = os.path.dirname(PROD_DB)
OLD_TABLE = "stock_daily"
SHADOW_TABLES = ("stock_daily_adj", "stock_daily_raw_new")
DROP_FILES = ("rebuild_progress.json", "prod_rebuild_audit.jsonl")
KEEP_FILES = ("bs_quota_prod.json", "scheduler_pause_backup.json",
              "scheduler_config.json")
EXPECTED_OLD_ROWS = 6577120


def _stat(p: str) -> Any:
    if not os.path.exists(p):
        return None
    st = os.stat(p)
    return (int(st.st_mtime_ns), int(st.st_size))


def _sha(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _old_rows() -> int:
    c = sqlite3.connect("file:%s?mode=ro" % PROD_DB.replace("\\", "/"), uri=True)
    try:
        return int(c.execute("SELECT COUNT(*) FROM %s" % OLD_TABLE).fetchone()[0])
    finally:
        c.close()


def _shadow_rows() -> Dict[str, int]:
    c = sqlite3.connect("file:%s?mode=ro" % PROD_DB.replace("\\", "/"), uri=True)
    out: Dict[str, int] = {}
    try:
        for t in SHADOW_TABLES:
            try:
                out[t] = int(c.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0])
            except sqlite3.Error:
                out[t] = -1
    finally:
        c.close()
    return out


def plan() -> str:
    audit = os.path.join(DATA, "prod_rebuild_audit.jsonl")
    backup = os.path.join(tempfile.gettempdir(),
                          "prod_rebuild_audit_FAILED_batch_%s.jsonl"
                          % time.strftime("%Y%m%dT%H%M%S"))
    lines = [
        "=" * 68,
        "生产库失败批次清理计划（--yes 才执行；本脚本由 team-lead 运行）",
        "=" * 68,
        "生产库：%s" % PROD_DB,
        "旧表 %s 行数：%d（清理前后必须恒等，一字不动）" % (OLD_TABLE, _old_rows()),
        "影子表当前行数：%s（将 DROP）" % _shadow_rows(),
        "",
        "步骤：",
        "  1) 备份审计账本（append-only 纪律，不无声抹掉）：",
        "     %s" % audit,
        "     → %s" % backup,
        "     sha256 留下；备份成功才继续。",
        "  2) DROP 两张影子表：%s" % (", ".join(SHADOW_TABLES),),
        "  3) 删除失败批次文件：%s" % (", ".join(DROP_FILES),),
        "  4) 保留（不动）：%s" % (", ".join(KEEP_FILES),),
        "     · bs_quota_prod.json：125 次真实消耗，不能回退；",
        "     · scheduler_pause_backup.json：调度器仍暂停，留待恢复；",
        "     · scheduler_config.json：enabled=false，清理阶段保持暂停、不恢复。",
        "  5) 复查：旧表行数==%d、影子表不存在、quota mtime 不变。" % EXPECTED_OLD_ROWS,
        "=" * 68,
    ]
    return "\n".join(lines)


def execute() -> int:
    print(plan())
    if _old_rows() != EXPECTED_OLD_ROWS:
        print("拒绝：旧表行数 != %d，状态异常，停止清理。" % EXPECTED_OLD_ROWS,
              file=sys.stderr)
        return 2
    audit = os.path.join(DATA, "prod_rebuild_audit.jsonl")
    backup = os.path.join(tempfile.gettempdir(),
                          "prod_rebuild_audit_FAILED_batch_%s.jsonl"
                          % time.strftime("%Y%m%dT%H%M%S"))
    # 1) 备份审计（append-only 纪律）
    if os.path.exists(audit):
        shutil.copy2(audit, backup)
        ok_backup = os.path.exists(backup) and _sha(backup) == _sha(audit)
        print("✓ 审计备份：%s sha256=%s 一致=%s" % (backup, _sha(backup)[:16], ok_backup))
        if not ok_backup:
            print("拒绝：审计备份校验失败，停止清理。", file=sys.stderr)
            return 2
    else:
        print("ℹ 审计账本不存在，跳过备份")

    quota_before = _stat(os.path.join(DATA, "bs_quota_prod.json"))

    # 2) DROP 影子表（只这两张）
    c = sqlite3.connect(PROD_DB, timeout=60)
    try:
        for t in SHADOW_TABLES:
            c.execute("DROP TABLE IF EXISTS %s" % t)
        c.commit()
        print("✓ 已 DROP 影子表：%s" % ", ".join(SHADOW_TABLES))
    finally:
        c.close()

    # 3) 删失败批次文件
    for name in DROP_FILES:
        p = os.path.join(DATA, name)
        if os.path.exists(p):
            os.remove(p)
            print("✓ 已删除：%s" % p)

    # 4) 复查
    rows_after = _old_rows()
    shadows_after = _shadow_rows()
    quota_after = _stat(os.path.join(DATA, "bs_quota_prod.json"))
    sched = os.path.join(DATA, "scheduler_config.json")
    sched_enabled = None
    if os.path.exists(sched):
        try:
            sched_enabled = json.load(open(sched, encoding="utf-8")).get("enabled")
        except Exception:
            pass
    print("\n=== 清理后复查 ===")
    print("旧表 %s 行数=%d 一致=%s" % (OLD_TABLE, rows_after, rows_after == EXPECTED_OLD_ROWS))
    print("影子表=%s（应全 -1=不存在）" % shadows_after)
    print("quota mtime 未变=%s" % (quota_before == quota_after))
    print("scheduler_config enabled=%s（应保持 False，未恢复）" % sched_enabled)
    print("保留文件存在性=%s" % {f: os.path.exists(os.path.join(DATA, f))
                               for f in KEEP_FILES})
    ok_all = (rows_after == EXPECTED_OLD_ROWS
              and all(v == -1 for v in shadows_after.values())
              and quota_before == quota_after
              and sched_enabled is False)
    print("\n清理结果：%s" % ("PASS" if ok_all else "FAIL（请人工核对）"))
    return 0 if ok_all else 3


def main() -> int:
    ap = argparse.ArgumentParser(description="生产库失败批次清理（只 DROP 两张影子表）")
    ap.add_argument("--yes", action="store_true", help="确认执行；不带只打印计划")
    args = ap.parse_args()
    if not args.yes:
        print(plan())
        print("\n（未带 --yes，仅打印计划，未执行任何删除）")
        return 0
    return execute()


if __name__ == "__main__":
    raise SystemExit(main())
