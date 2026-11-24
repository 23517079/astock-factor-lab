#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_sentiment_update.py — 情绪采集外层加固（tools/sentiment_update.py）。

被测对象
--------
`run()` 是调度器 `sentiment` 任务唯一的入口（18:30 起它），它的返回值就是调度器
判读的退出码，所以这四条语义必须钉死：

  0  成功 / 「已是最新」跳过      ← 幂等，别在同一天重复抓几百个页面
  1  采集失败（上游非零退出/异常） ← 但**绝不**清空已有 latest.json
  2  超时（已 kill）              ← 上游卡死不能一直占着调度槽位
  -  任何情况都不许把异常抛给调度线程（scheduler.run_sentiment 兜不住栈）

同时钉住两个"承重"点（必红必绿）：
  * 幂等判定看的是 `latest.json` 的 marketDate == 今天：数据日=今天 → 不执行；
    数据日=昨天 → 必须执行。若把 `==` 写成 `!=`（或恒 False），两条断言必然翻转。
  * 退出码 2 真的来自超时：同一个睡眠 stub，timeout=1 → 2（且耗时被截断），
    timeout=30 → 0（跑完）。若把 timeout 传丢/没 kill，两条会同时错。

隔离
----
全程用 temp 目录造假的 `sentiment-community`（含本地 stub `update_index.py`），
不联网、不碰真实上游、不写生产 `data/sentiment_status.json`（末尾校验 mtime+size）。

运行：python -B tests/test_sentiment_update.py     （约 5 秒，含两次 1~3 秒的真实子进程）
"""
from __future__ import annotations

import inspect
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))       # sequoia-service
if HERE not in sys.path:
    sys.path.insert(0, HERE)
TOOLS = os.path.join(HERE, "tools")
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

PASS = 0
FAIL = 0
FAILS = []

_TMP = tempfile.mkdtemp(prefix="sentiment_update_")
# 默认落点也指到 temp：即使某个用例忘了传 status_path，也不许写生产
os.environ["SENTIMENT_DIR"] = os.path.join(_TMP, "sentiment-community-default")
os.environ["SENTIMENT_STATUS_PATH"] = os.path.join(_TMP, "default_status.json")

import sentiment_update as SU                                  # noqa: E402

PROD_STATUS = os.path.join(HERE, "data", "sentiment_status.json")
TODAY = SU.datetime.now().strftime("%Y-%m-%d")


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s%s" % (name, ("  " + extra) if extra else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  [FAIL] %s%s" % (name, ("  " + extra) if extra else ""))


def _stamp(path):
    try:
        st = os.stat(path)
        return (round(st.st_mtime, 3), st.st_size)
    except OSError:
        return None


# ── 夹具：造假的上游目录 ─────────────────────────────────────
# stub 一律"在当前工作目录留 ran.txt"作为"真的被执行过"的证据。
STUB_RAN = "import os\nopen('ran.txt', 'w', encoding='utf-8').write('1')\n"
STUB_OK = ("import json, os, datetime\n"
           "os.makedirs('data', exist_ok=True)\n"
           "d = datetime.datetime.now().strftime('%Y-%m-%d')\n"
           "json.dump({'marketDate': d, 'scores': {'composite': 55.0}},\n"
           "          open('data/latest.json', 'w', encoding='utf-8'))\n")
STUB_FAIL = ("import sys\n"
             "sys.stderr.write('采集被拒：HTTP 403 forbidden（第 2/308 源）\\n')\n"
             "sys.exit(3)\n")
STUB_SLEEP = "import time\ntime.sleep(3)\n"


def scenario(name, stub, latest_market_date=None):
    """造一个假上游目录，返回 (dir, status_path)。"""
    d = os.path.join(_TMP, name)
    data = os.path.join(d, "data")
    os.makedirs(data, exist_ok=True)
    with open(os.path.join(d, "update_index.py"), "w", encoding="utf-8") as fh:
        fh.write(stub)
    if latest_market_date is not None:
        with open(os.path.join(data, "latest.json"), "w", encoding="utf-8") as fh:
            json.dump({"marketDate": latest_market_date,
                       "scores": {"composite": 47.0}}, fh)
    return d, os.path.join(_TMP, name + "_status.json")


def ran(d):
    return os.path.exists(os.path.join(d, "ran.txt"))


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def quiet(*_a, **_k):
    pass


# ── 用例 ───────────────────────────────────────────────────
def case_route_wired():
    print("\n[D] 调度器 / CLI 接线：18:30 的 sentiment 任务真的指向本脚本")
    import scheduler                                          # noqa: E402
    ok("D1 DEFAULT_CFG 有 sentiment_time = 18:30",
       scheduler.DEFAULT_CFG.get("sentiment_time") == "18:30",
       str(scheduler.DEFAULT_CFG.get("sentiment_time")))
    src = inspect.getsource(scheduler)
    ok("D2 run_sentiment 起的脚本是 tools/sentiment_update.py",
       '"tools"' in src and '"sentiment_update.py"' in src)
    ok("D3 调度器给的外层超时比内层 1800s 宽（让内层先记 timeout=True）",
       scheduler.SENTIMENT_TIMEOUT > SU.DEFAULT_TIMEOUT,
       "%ss > %ss" % (scheduler.SENTIMENT_TIMEOUT, SU.DEFAULT_TIMEOUT))
    ok("D4 本脚本三个退出码常量语义在 docstring 里写清（0/1/2）",
       all(s in (SU.__doc__ or "") for s in ("0  成功", "1  采集失败", "2  超时")))


def case_idempotent():
    print("\n[G1] 幂等：数据日已是今天 → exit 0 且不起子进程")
    d, st = scenario("idem_today", STUB_RAN, latest_market_date=TODAY)
    msgs = []
    t0 = time.time()
    rc = SU.run(sentiment_dir=d, status_path=st, emit=msgs.append)
    dt = time.time() - t0
    s = read_json(st) or {}
    ok("G1a 返回 0", rc == 0, "rc=%r" % (rc,))
    ok("G1b status.ok=True 且 skipped=up-to-date",
       s.get("ok") is True and s.get("skipped") == "up-to-date", repr(s.get("skipped")))
    ok("G1c 上游 stub 未被启动（无 ran.txt）", ran(d) is False)
    ok("G1d 没有等到子进程（<1.5s 就返回）", dt < 1.5, "%.2fs" % dt)
    ok("G1e status.exitCode=0", s.get("exitCode") == 0, repr(s.get("exitCode")))
    ok("G1f status 里留了数据日可判读", s.get("tradeDate") == TODAY, repr(s.get("tradeDate")))
    ok("G1g 提示语说清了「跳过」原因",
       any("已是最新" in m for m in msgs), str(msgs[-1:])[:70])


def case_idempotent_must_not_skip():
    print("\n[G2] 幂等不得误伤：数据日不是今天 → 必须真的跑")
    d, st = scenario("idem_yesterday", STUB_RAN, latest_market_date="2020-01-02")
    rc = SU.run(sentiment_dir=d, status_path=st, emit=quiet)
    s = read_json(st) or {}
    ok("G2a 返回 0（stub 正常退出）", rc == 0, "rc=%r" % (rc,))
    ok("G2b 上游 stub 确实被执行（有 ran.txt）", ran(d) is True)
    ok("G2c skipped 为空（不是跳过路径）", s.get("skipped") is None, repr(s.get("skipped")))


def case_force():
    print("\n[G3] --force：无视幂等强制重跑")
    d, st = scenario("force", STUB_RAN, latest_market_date=TODAY)
    rc = SU.run(force=True, sentiment_dir=d, status_path=st, emit=quiet)
    ok("G3a 返回 0", rc == 0, "rc=%r" % (rc,))
    ok("G3b 明明「已是最新」也真的执行了（有 ran.txt）", ran(d) is True)


def case_timeout():
    print("\n[G4] 超时：到点 kill，返回 2（不抛异常）")
    d, st = scenario("timeout", STUB_SLEEP)
    msgs = []
    t0 = time.time()
    try:
        rc = SU.run(timeout=1, sentiment_dir=d, status_path=st, emit=msgs.append)
        raised = None
    except BaseException as exc:                                # noqa: BLE001
        rc, raised = None, exc
    dt = time.time() - t0
    s = read_json(st) or {}
    ok("G4a 不抛异常", raised is None, repr(raised))
    ok("G4b 返回 2（超时专码）", rc == 2, "rc=%r" % (rc,))
    ok("G4c 真的被截断了（<2.5s，stub 要睡 3s）", dt < 2.5, "%.2fs" % dt)
    ok("G4d status.timeout=True", s.get("timeout") is True, repr(s.get("timeout")))
    ok("G4e status.ok=False 且 exitCode 为空",
       s.get("ok") is False and s.get("exitCode") is None,
       "ok=%r exitCode=%r" % (s.get("ok"), s.get("exitCode")))
    ok("G4f durationSec 落在 (0, 2.5) 之间（是实测不是常量）",
       isinstance(s.get("durationSec"), (int, float)) and 0 < s["durationSec"] < 2.5,
       repr(s.get("durationSec")))
    ok("G4g 留了「超时已 kill」痕迹", any("超时" in m for m in msgs), str(msgs[-1:])[:60])


def case_timeout_flip():
    print("\n[G4b] 承重对照：同一个 stub，超时放宽 → 返回 0（证明 2 是超时造成的）")
    d, st = scenario("timeout_wide", STUB_SLEEP)
    t0 = time.time()
    rc = SU.run(timeout=30, sentiment_dir=d, status_path=st, emit=quiet)
    dt = time.time() - t0
    s = read_json(st) or {}
    ok("G4h 返回 0（跑完）", rc == 0, "rc=%r" % (rc,))
    ok("G4i 耗时 ≥2.5s（真的等到了 stub 自己结束）", dt >= 2.5, "%.2fs" % dt)
    ok("G4j status.timeout=False 且 exitCode=0",
       s.get("timeout") is False and s.get("exitCode") == 0,
       "timeout=%r exitCode=%r" % (s.get("timeout"), s.get("exitCode")))


def case_failure():
    print("\n[G5] 采集失败：返回 1，且绝不清空已有 latest.json")
    d, st = scenario("failure", STUB_FAIL, latest_market_date="2020-01-02")
    latest = os.path.join(d, "data", "latest.json")
    before = _stamp(latest)
    payload_before = read_json(latest)
    rc = SU.run(sentiment_dir=d, status_path=st, emit=quiet)
    s = read_json(st) or {}
    ok("G5a 返回 1（采集失败专码）", rc == 1, "rc=%r" % (rc,))
    ok("G5b status.ok=False", s.get("ok") is False)
    ok("G5c status.exitCode 透传上游非零码 3", s.get("exitCode") == 3, repr(s.get("exitCode")))
    ok("G5d stderrTail 留了原因（含 403）", "403" in str(s.get("stderrTail")),
       str(s.get("stderrTail"))[:60])
    ok("G5e stderrTail ≤500 字（不会把日志灌进状态文件）",
       len(str(s.get("stderrTail"))) <= 500, str(len(str(s.get("stderrTail")))))
    ok("G5f 已有 latest.json 的 (mtime,size) 未变 —— 失败不清空旧数据",
       _stamp(latest) == before, "before=%r after=%r" % (before, _stamp(latest)))
    ok("G5g 已有 latest.json 的内容也没被改写",
       read_json(latest) == payload_before, repr(read_json(latest))[:60])


def case_missing_entry():
    print("\n[G6] 上游入口缺失：返回 1，不抛，状态里写明原因")
    d = os.path.join(_TMP, "no_entry")
    os.makedirs(os.path.join(d, "data"), exist_ok=True)
    st = os.path.join(_TMP, "no_entry_status.json")
    rc = SU.run(sentiment_dir=d, status_path=st, emit=quiet)
    s = read_json(st) or {}
    ok("G6a 返回 1", rc == 1, "rc=%r" % (rc,))
    ok("G6b status.error 指明是入口不存在",
       "入口不存在" in str(s.get("error")), str(s.get("error"))[:60])
    ok("G6c status.ok=False", s.get("ok") is False)


def case_success():
    print("\n[G7] 成功：返回 0，并把新数据日写进状态")
    d, st = scenario("success", STUB_OK)
    rc = SU.run(sentiment_dir=d, status_path=st, emit=quiet)
    s = read_json(st) or {}
    ok("G7a 返回 0", rc == 0, "rc=%r" % (rc,))
    ok("G7b status.ok=True 且 exitCode=0",
       s.get("ok") is True and s.get("exitCode") == 0,
       "ok=%r exitCode=%r" % (s.get("ok"), s.get("exitCode")))
    ok("G7c 数据日是新采到的今天（不是旧快照的值）",
       s.get("tradeDate") == TODAY, repr(s.get("tradeDate")))
    ok("G7d 上游产物真的出现了（data/latest.json）",
       os.path.exists(os.path.join(d, "data", "latest.json")))
    ok("G7e 没留下 .tmp 残渣（原子写的收尾）",
       os.path.exists(st + ".tmp") is False)


def case_reader_robust():
    print("\n[G8] latest_trade_date：坏文件/缺文件都不抛")
    bad = os.path.join(_TMP, "bad.json")
    with open(bad, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    ok("G8a 坏 JSON → None", SU.latest_trade_date(bad) is None)
    ok("G8b 不存在 → None", SU.latest_trade_date(os.path.join(_TMP, "nope.json")) is None)
    nudged = os.path.join(_TMP, "diag.json")
    with open(nudged, "w", encoding="utf-8") as fh:
        json.dump({"diagnostics": {"marketDate": "2020-03-04"}}, fh)
    ok("G8c 顶层缺 marketDate 时回退 diagnostics.marketDate",
       SU.latest_trade_date(nudged) == "2020-03-04", repr(SU.latest_trade_date(nudged)))
    ok("G8d _tail 保留尾部且 ≤500 字",
       SU._tail("x" * 900, 500) == "x" * 500 and len(SU._tail("abc", 500)) == 3)


def case_dry_run():
    print("\n[G9] --dry-run：只说不做，不起子进程、不写状态文件")
    d, st = scenario("dry", STUB_RAN)
    msgs = []
    rc = SU.run(dry_run=True, sentiment_dir=d, status_path=st, emit=msgs.append)
    ok("G9a 返回 0", rc == 0, "rc=%r" % (rc,))
    ok("G9b 上游 stub 未执行", ran(d) is False)
    ok("G9c 没写状态文件", os.path.exists(st) is False)
    ok("G9d 报了将要执行的命令", any("dry-run" in m for m in msgs), str(msgs[-1:])[:70])


def case_write_point():
    print("\n[G10] 写点唯一且可覆盖：不写生产、不碰数据库")
    src = inspect.getsource(SU)
    ok("G10a 源码里没有 sqlite3 / 数据库写点",
       "sqlite3" not in src, "found" if "sqlite3" in src else "")
    ok("G10b 只有 save_status 一处写文件",
       src.count("os.replace(") == 1 and src.count('open(tmp, "w"') == 1,
       "replace=%d open=%d" % (src.count("os.replace("), src.count('open(tmp, "w"')))
    ok("G10c 顶部有 __WRITE_PROD__ 声明（供 isolation_scan 归类）",
       "__WRITE_PROD__" in src)
    ok("G10d 状态落点可被 set_status_path 覆盖",
       SU.set_status_path(os.path.join(_TMP, "x.json")).endswith("x.json"))
    ok("G10e set_status_path(None) 回到默认 STATUS_PATH",
       SU.set_status_path(None) == SU.STATUS_PATH)
    # 注意：本文件的 env 把 SENTIMENT_STATUS_PATH 指到了 temp，所以这里比的是**源码里
    # 的默认落点**（写侧 "data/sentiment_status.json" vs 读侧同样的文件名），不是运行值。
    with open(os.path.join(HERE, "server.py"), encoding="utf-8") as fh:
        src_sv = fh.read()
    ok("G10f 默认落点与 server.py 读的是同一个 data/sentiment_status.json（写读对齐）",
       'os.path.join(HERE, "data", "sentiment_status.json")' in src
       and 'os.path.join(DATA_DIR, "sentiment_status.json")' in src_sv,
       "写侧=%s 读侧=%s" % ('os.path.join(HERE, ...)' in src,
                           'os.path.join(DATA_DIR, "sentiment_status.json")' in src_sv))


def case_prod_untouched(before):
    print("\n[I] 生产状态文件未动：全套用例都在 temp 里跑")
    after = _stamp(PROD_STATUS)
    ok("I1 data/sentiment_status.json 的 (mtime,size) 未变",
       before == after, "before=%r after=%r" % (before, after))
    ok("I2 真实上游 latest.json 未被本次测试改写（只读判定靠 ran.txt 隔离）",
       os.path.exists(os.path.join(_TMP, "sentiment-community-default")) is False)


def main():
    print("=" * 78)
    print("tests/test_sentiment_update.py — 情绪采集外层加固（超时/幂等/退出码/不抛）")
    print("临时目录：%s" % _TMP)
    print("今天：%s" % TODAY)
    print("=" * 78)
    prod_before = _stamp(PROD_STATUS)
    cases = [case_route_wired, case_idempotent, case_idempotent_must_not_skip,
             case_force, case_timeout, case_timeout_flip, case_failure,
             case_missing_entry, case_success, case_reader_robust,
             case_dry_run, case_write_point]
    for fn in cases:
        try:
            fn()
        except Exception:                                       # noqa: BLE001
            global FAIL
            FAIL += 1
            FAILS.append("%s(异常)" % fn.__name__)
            print("  [FAIL] %s 抛异常：" % fn.__name__)
            import traceback
            traceback.print_exc()
    case_prod_untouched(prod_before)
    print("\n" + "-" * 78)
    if FAIL:
        print("RESULT pass=%d fail=%d  失败用例：%s" % (PASS, FAIL, ", ".join(FAILS)))
    else:
        print("RESULT pass=%d fail=0  全部通过" % PASS)
    print("-" * 78)
    shutil.rmtree(_TMP, ignore_errors=True)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
