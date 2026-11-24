#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/sentiment_update.py — 散户社区情绪面板的**采集外层加固**。

它不是常驻服务，而是每天跑一次的子进程（调度器 `sentiment` 任务 18:30 起它）。
上游 `sentiment-community/update_index.py` 自己做得好（原子写 data.js / latest.json、
结构化退出码、每源超时与重试），但**没有**人从外面兜住它：

  * 它一旦卡住（网络半死），没有外层超时就会一直挂着 → 这里 `timeout=1800` 到点 kill；
  * 它失败时退出码 1/16/17/33，谁跑谁记？→ 这里统一记进 `data/sentiment_status.json`；
  * 同一天重复跑会白抓几百个页面 → 这里做幂等：`latest.json` 的 marketDate 已是今天
    就直接 exit 0，不重复采集；
  * 采集失败**绝不能**把已有数据弄没 → 这里不写 latest.json（上游本来就是原子写 +
    保留上次），只在 status 里记失败。

退出码（供调度器/人工判读）：
    0  成功（或「已是最新」跳过）
    1  采集失败（上游非零退出 / 异常）
    2  超时（已 kill）

用法：
    python tools/sentiment_update.py            # 正常跑（幂等）
    python tools/sentiment_update.py --force    # 无视「已是最新」，强制重跑
    python tools/sentiment_update.py --dry-run  # 只报会不会跑，不真的采集
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # sequoia-service
PROJECT_ROOT = os.path.dirname(HERE)                                  # 投资记录

SENTIMENT_DIR = os.environ.get("SENTIMENT_DIR") or os.path.join(PROJECT_ROOT, "sentiment-community")
LATEST_PATH = os.path.join(SENTIMENT_DIR, "data", "latest.json")
STATUS_PATH = (os.environ.get("SENTIMENT_STATUS_PATH")
               or os.path.join(HERE, "data", "sentiment_status.json"))
ENTRY = "update_index.py"
DEFAULT_TIMEOUT = 1800          # 30 分钟；上游全量抓 4 平台 × 30 板块，正常 5~12 分钟

# 状态文件的实际写入目标。默认 = STATUS_PATH；`run(status_path=...)`（测试 / 手工排查）
# 通过 set_status_path() 覆盖它。做成「单写入口」有两个原因：一是本脚本只允许写这一个
# 文件，二是路径一旦散成多个可选形参，静态审计（tests/isolation_scan.py）就无法判定
# 这个写点到底落在哪，只能记成 UNCLASSIFIED。
_STATUS_PATH = STATUS_PATH

# 写生产声明（供 tests/isolation_scan.py 归类）：只写状态文件，不碰任何库。
__WRITE_PROD__ = (
    ("save_status", "_STATUS_PATH",
     "采集状态记录 data/sentiment_status.json：页面与排障都要看出「今天采集成没成、为什么」，"
     "必须与 sequoia-service 其他状态文件同目录、跨进程持久；本脚本无 --db 形参、只写这一个"
     "文件、不碰数据库，不在 pipeline 调用图内，按设计写生产（可由 SENTIMENT_STATUS_PATH 覆盖）"),
)


def _now_text():
    return datetime.now().isoformat(timespec="seconds")


def read_latest(path=None):
    """读上游最新快照；读不到给 {}（不抛）。"""
    path = path or LATEST_PATH
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def latest_trade_date(path=None):
    """上游快照的数据日（marketDate）；没有给 None。"""
    raw = read_latest(path)
    diag = raw.get("diagnostics") if isinstance(raw.get("diagnostics"), dict) else {}
    return raw.get("marketDate") or diag.get("marketDate")


def set_status_path(path):
    """覆盖状态文件落点（None/空 = 回到默认 STATUS_PATH）。返回生效路径。"""
    global _STATUS_PATH
    _STATUS_PATH = path or STATUS_PATH
    return _STATUS_PATH


def save_status(payload):
    """原子写状态文件（tmp + os.replace）；写失败只告警，不影响采集结果。"""
    path = _STATUS_PATH
    data = dict(payload)
    data["updatedAt"] = _now_text()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        print("[警告] 状态文件写入失败：%s" % exc, flush=True)
    return data


def _tail(text, limit=500):
    """stderr 尾巴（≤500 字），用于事后复盘失败原因。"""
    s = (text or "").strip()
    return s[-limit:] if len(s) > limit else s


def run(force=False, timeout=DEFAULT_TIMEOUT, dry_run=False,
        sentiment_dir=None, status_path=None, emit=print):
    """跑一次采集。

    Returns:
        退出码（0 成功/已最新，1 失败，2 超时）。
    """
    sdir = sentiment_dir or SENTIMENT_DIR
    entry = os.path.join(sdir, ENTRY)
    today = datetime.now().strftime("%Y-%m-%d")
    started_at = _now_text()
    t0 = time.time()
    set_status_path(status_path)                 # 本次运行的状态落点（默认 STATUS_PATH）

    base = {"ok": False, "exitCode": None, "startedAt": started_at, "finishedAt": None,
            "durationSec": 0.0, "timeout": False, "stderrTail": "", "skipped": None,
            "tradeDate": None, "sentimentDir": sdir}

    if not os.path.exists(entry):
        msg = "上游入口不存在：%s" % entry
        emit("✗ " + msg)
        save_status(dict(base, error=msg, finishedAt=_now_text()))
        return 1

    trade_date = latest_trade_date(os.path.join(sdir, "data", "latest.json"))
    if not force and trade_date == today:
        # 幂等：今天的已经采过了，不要再抓一遍（一次全量 ≈ 几百个页面请求）
        emit("✓ 已是最新（数据日 %s = 今天），跳过重复采集" % trade_date)
        save_status(dict(base, ok=True, exitCode=0, skipped="up-to-date",
                         finishedAt=_now_text(), tradeDate=trade_date))
        return 0
    if dry_run:
        emit("（dry-run）将会执行：%s %s（cwd=%s，超时 %ds）"
             % (sys.executable, ENTRY, sdir, timeout))
        return 0

    emit("开始采集散户社区情绪（cwd=%s，超时 %ds）……" % (sdir, timeout))
    try:
        proc = subprocess.run(
            [sys.executable, ENTRY],
            cwd=sdir, timeout=timeout,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        rc = proc.returncode
        err_tail = _tail(proc.stderr)
        out_tail = _tail(proc.stdout)
    except subprocess.TimeoutExpired as exc:
        # 上游卡死：到点必须停，否则会一直占着调度器的一个槽位
        rc = 2
        err_tail = _tail("超时 %ds 已 kill：%s" % (timeout, getattr(exc, "stderr", "") or ""))
        out_tail = _tail(getattr(exc, "stdout", "") or "")
        save_status(dict(base, ok=False, exitCode=None, timeout=True,
                         stderrTail=err_tail, stdoutTail=out_tail,
                         durationSec=round(time.time() - t0, 1),
                         finishedAt=_now_text(), tradeDate=latest_trade_date(
                             os.path.join(sdir, "data", "latest.json"))))
        emit("✗ 采集超时（%ds），已 kill" % timeout)
        return 2
    except Exception as exc:                     # 绝不把异常抛给调度线程
        msg = "启动子进程失败：%s" % exc
        emit("✗ " + msg)
        save_status(dict(base, ok=False, exitCode=None, error=msg,
                         durationSec=round(time.time() - t0, 1),
                         finishedAt=_now_text()))
        return 1

    ok = rc == 0
    new_trade_date = latest_trade_date(os.path.join(sdir, "data", "latest.json"))
    payload = dict(base, ok=ok, exitCode=rc, stderrTail=err_tail, stdoutTail=out_tail,
                   durationSec=round(time.time() - t0, 1), finishedAt=_now_text(),
                   tradeDate=new_trade_date)
    save_status(payload)
    if ok:
        emit("✓ 采集完成，耗时 %.1fs，数据日 %s" % (time.time() - t0, new_trade_date))
        return 0
    emit("✗ 采集失败 rc=%s（数据仍保留上一份），stderr 尾部：%s" % (rc, err_tail[:200]))
    return 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="散户社区情绪面板采集（外层加固版）")
    ap.add_argument("--force", action="store_true", help="无视「已是最新」，强制重跑")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="超时秒数（默认 1800）")
    ap.add_argument("--dry-run", action="store_true", help="只报会不会跑，不真的采集")
    ap.add_argument("--sentiment-dir", default="", help="上游目录（默认 ../sentiment-community）")
    ap.add_argument("--status-path", default="", help="状态文件路径（默认 data/sentiment_status.json）")
    args = ap.parse_args(argv)
    return run(force=args.force, timeout=args.timeout, dry_run=args.dry_run,
               sentiment_dir=(args.sentiment_dir or None),
               status_path=(args.status_path or None))


if __name__ == "__main__":
    sys.exit(main())
