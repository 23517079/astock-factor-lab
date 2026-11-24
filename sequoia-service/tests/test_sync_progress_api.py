#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_sync_progress_api.py — /api/sync-progress 的四态语义 + 只读铁证。

被测对象
--------
`server.sync_progress()`（GET /api/sync-progress 的响应体），前端 nav.js 每 5 秒拉一次，
在页面顶部画「⬇ 增量 2740/5030 · 54%」。这个接口一旦判错状态，用户就会看到
「增量完成」而实际还在跑，或者反过来 —— 比没有进度条更坏，所以四态必须钉死：

  * 无进度文件              → running=False, finished=False, hasFile=False
  * runDate != 今天         → running=False, finished=False（昨天的记录不算在跑）
  * 今天 且 done >= total   → finished=True,  running=False
  * 今天 且 done <  total   → updatedAt 距今 ≤180s → running=True
                              超过 180s            → running=False, stale=True

隔离（必读）
------------
`server.py` 模块级建 `DataEngine`，`engine._init_db()` 每次 `CREATE TABLE IF NOT EXISTS`
+ `commit()` —— 任何 `import server` 都会在**目标库**开一次写事务。所以本测试在
import 之前把 `SEQUOIA_DB` 指到 temp 隔离库；`INCR_PROGRESS_PATH` 由它派生
（规则 = 库路径 + ".incr_progress.json"，与 rebuild_daily.progress_path_for 一致）。
全程不碰生产库、不碰生产进度文件。

关于「只读」判据的两个坑（写在测试里，免得后人误判）：
  1. WAL 模式的库，只读连接在目录里**没有** -wal/-shm 时会自己把它们建出来（SQLite
     行为）。所以判据是「库文件本身 mtime/size 不变 + 查询结果不变」，不是
     「目录里没出现新文件」。生产库这两个文件本来就有（服务 + 增量进程在用）。
  2. 测试跑的时候生产增量可能正在跑（每 20 票写一次进度文件），生产进度文件的
     mtime 随时会被**别人**改。所以 I2 用「紧窗口重试采样」，并在证据不足时
     显式说明，不假装自己是原子快照。

运行：python -B tests/test_sync_progress_api.py
"""
from __future__ import annotations

import datetime
import inspect
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import traceback

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PASS = 0
FAIL = 0
FAILS = []

# ⚠️ 必须在 import server **之前**设定：DB_PATH / DATA_DIR / INCR_PROGRESS_PATH 都由它派生。
_TMP = tempfile.mkdtemp(prefix="sync_progress_")
ISO_DB = os.path.join(_TMP, "iso.db")
os.environ["SEQUOIA_DB"] = ISO_DB
os.environ.pop("SEQUOIA_INCR_PROGRESS", None)   # 走「库路径 + .incr_progress.json」默认规则

import server                                        # noqa: E402

PROD_DB = os.path.join(HERE, "data", "sequoia_v2.db")
PROD_PROG = PROD_DB + ".incr_progress.json"
PROG = server.INCR_PROGRESS_PATH
TODAY = datetime.date.today().isoformat()
YESTERDAY = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s%s" % (name, ("  " + extra) if extra else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  [FAIL] %s%s" % (name, ("  " + extra) if extra else ""))


def note(msg):
    print("  [NOTE] %s" % msg)


# ── 夹具 ────────────────────────────────────────────────────
def iso_ago(seconds):
    """`seconds` 秒前的本地朴素时间（与 rebuild_daily.save_progress 的格式同源）。"""
    return (datetime.datetime.now() - datetime.timedelta(seconds=seconds)).isoformat(timespec="seconds")


def make_prog(done, *, run_date=TODAY, age=5, failed=0, total=None, tail=""):
    """造一份和 rebuild_daily.save_progress 结构一致的 progress。"""
    obj = {
        "runDate": run_date,
        "done": ["%06d" % i for i in range(done)],
        "updated": [{"symbol": "%06d" % i, "bars": 1} for i in range(done)],
        "skipped": [],
        "failed": [{"symbol": "9%05d" % i, "error": "模拟失败"} for i in range(failed)],
        "updatedAt": iso_ago(age),
    }
    if total is not None:
        obj["total"] = total
    if tail:
        obj["_note"] = tail
    return obj


def write_prog(obj):
    with open(PROG, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False)
    server.clear_sync_caches()      # 刚写完立刻读：显式清缓存，不吃 2 秒 TTL 的闭门羹


def rm_prog():
    if os.path.exists(PROG):
        os.remove(PROG)
    server.clear_sync_caches()


def stamp(path):
    """(mtime, size)；文件不存在给 None。"""
    try:
        st = os.stat(path)
        return (round(st.st_mtime, 6), st.st_size)
    except OSError:
        return None


# ── I: 隔离 / 只读 ──────────────────────────────────────────
def case_isolation():
    print("\n[I] 隔离：路径常量全在 temp，生产文件一个字节都不该被我们碰")
    ok("I0 server.DB_PATH 指向 temp 隔离库",
       os.path.abspath(server.DB_PATH).startswith(os.path.abspath(_TMP)),
       server.DB_PATH)
    ok("I0b INCR_PROGRESS_PATH = 库路径 + '.incr_progress.json'（与 rebuild_daily 同规则）",
       os.path.abspath(PROG) == os.path.abspath(ISO_DB + ".incr_progress.json"),
       PROG)
    ok("I0c 进度文件路径不是生产那一份",
       os.path.abspath(PROG) != os.path.abspath(PROD_PROG))


def prod_prog_age():
    """生产进度文件的「多久没更新」（秒）；读不到给 None。用来识别外部写入者。"""
    try:
        with open(PROD_PROG, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return server._age_seconds(data.get("updatedAt"), stamp(PROD_PROG)[0] if stamp(PROD_PROG) else None)
    except Exception:
        return None


def case_prod_untouched():
    print("\n[I] 只读铁证：跑完整套用例，生产库/生产进度文件不该被改动")
    db_unchanged = prog_unchanged = False
    for _ in range(3):
        b_db, b_prog = stamp(PROD_DB), stamp(PROD_PROG)
        for _i in range(5):
            server.sync_progress()      # 路径全在 temp；这一步只可能读 temp
        a_db, a_prog = stamp(PROD_DB), stamp(PROD_PROG)
        db_unchanged = (b_db == a_db)
        prog_unchanged = (b_prog == a_prog)
        if db_unchanged and prog_unchanged:
            break
    age = prod_prog_age()
    ok("I1 生产库 sequoia_v2.db 的 (mtime,size) 未被我们的调用改动",
       db_unchanged, "stamp=%r" % (stamp(PROD_DB),))
    if prog_unchanged:
        ok("I2 生产进度文件的 (mtime,size) 未变", True)
    else:
        # 增量进程每 20 票就往这个文件写一次 —— 变的可以是「别人」，但必须给证据
        external = age is not None and age <= server.PROGRESS_STALE_SEC
        ok("I2 生产进度文件未变（否则须证明是外部写入者改的）",
           external,
           "age=%.1fs（≤%.0fs 视为正在跑的增量进程自己写的）；我们的路径=%s"
           % (age if age is not None else -1, server.PROGRESS_STALE_SEC, PROG))
        if external:
            note("生产增量进程正在写 PROD_PROG（updatedAt %.1fs 前），本次调用路径为 temp" % age)

    # 决定性证据（不受外部写入者干扰）：把生产进度文件**复制**到 temp，指向副本再读，
    # 副本的 mtime/size 必须一动不动 —— 证明读路径本身是纯只读。
    copy = os.path.join(_TMP, "prod_prog_copy.incr_progress.json")
    if os.path.exists(PROD_PROG):
        shutil.copy2(PROD_PROG, copy)
        saved = server.INCR_PROGRESS_PATH
        try:
            server.INCR_PROGRESS_PATH = copy
            server.clear_sync_caches()
            b = stamp(copy)
            r = server.sync_progress()
            a = stamp(copy)
            ok("I3 读生产格式的进度副本：副本 (mtime,size) 不变（读路径纯只读）",
               b == a and r.get("hasFile") is True,
               "done=%s pct=%s" % (r.get("done"), r.get("pct")))
        finally:
            server.INCR_PROGRESS_PATH = saved
            server.clear_sync_caches()
    else:
        note("生产进度文件不存在（增量没跑过？），跳过 I3 副本检查")


def case_db_readonly():
    print("\n[I] 只读铁证：table_max_dates 用 mode=ro，不写库、不建库")
    p = os.path.join(_TMP, "ro_check.db")
    con = sqlite3.connect(p)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE stock_daily (symbol TEXT, date TEXT)")
    con.execute("INSERT INTO stock_daily VALUES ('000001','2026-11-20')")
    con.execute("INSERT INTO stock_daily VALUES ('000002','2026-11-21')")
    con.commit()
    con.close()
    b = stamp(p)
    mx = server.table_max_dates(p)
    a = stamp(p)
    ok("I4 小库 (mtime,size) 不变（只读打开没写数据）", b == a,
       "size=%s" % (b[1] if b else None))
    ok("I4b MAX(date) 正确取到 2026-11-21", mx.get("stock_daily") == "2026-11-21", str(mx.get("stock_daily")))
    ok("I4c 缺表给 None（不是 0、不是今天）",
       mx.get("stock_daily_adj") is None and mx.get("factor_panel") is None,
       "adj=%r panel=%r" % (mx.get("stock_daily_adj"), mx.get("factor_panel")))
    ok("I4d 失败不抛异常（返回值仍是三项齐全的 dict）",
       isinstance(mx, dict) and set(mx) == {"stock_daily", "stock_daily_adj", "factor_panel"})


# ── 路由接线 ────────────────────────────────────────────────
def case_route_wired():
    print("\n[D] 接线：do_GET 必须真的挂上 /api/sync-progress（否则前端永远 404）")
    src = inspect.getsource(server.Handler.do_GET)
    ok("D1 do_GET 中有 '/api/sync-progress' 分支且返回 sync_progress()",
       '"/api/sync-progress"' in src and "sync_progress()" in src)
    ok("D2 TOTAL_SYMBOLS 是常量 5030（不用 COUNT(DISTINCT symbol) 那种全表扫）",
       server.TOTAL_SYMBOLS == 5030)
    ok("D3 阈值常量 PROGRESS_STALE_SEC == 180",
       float(server.PROGRESS_STALE_SEC) == 180.0)


# ── G/M: 四态语义 ───────────────────────────────────────────
def case_g1_no_file():
    print("\n[G1] 无进度文件 → hasFile:false，不抛错、不瞎报在跑")
    rm_prog()
    r = server.sync_progress()
    ok("G1a hasFile=false", r.get("hasFile") is False)
    ok("G1b running=false / finished=false / stale=false",
       r.get("running") is False and r.get("finished") is False and r.get("stale") is False)
    ok("G1c done=0 / pct=0.0 / failed=0",
       r.get("done") == 0 and r.get("pct") == 0.0 and r.get("failed") == 0)
    ok("G1d 三表 MAX(date) 字段都在（隔离库无数据 → null，不是 0）",
       all(k in r for k in ("rawMax", "adjMax", "panelMax"))
       and r["adjMax"] is None and r["panelMax"] is None)


def case_g2_yesterday():
    print("\n[G2] runDate 是昨天 → 昨天的记录不算在跑")
    write_prog(make_prog(400, run_date=YESTERDAY, age=5))
    r = server.sync_progress()
    ok("G2a hasFile=true（文件在，只是不是今天的）", r.get("hasFile") is True)
    ok("G2b running=false", r.get("running") is False)
    ok("G2c finished=false", r.get("finished") is False)
    ok("G2d stale=false（今天还没开始，谈不上中断）", r.get("stale") is False)
    ok("G2e runDate 原样回传", r.get("runDate") == YESTERDAY)


def case_g3_running():
    print("\n[G3] 今天 + done<total + updatedAt 在 180 秒内 → running:true，pct 正确")
    write_prog(make_prog(2740, age=10))
    r = server.sync_progress()
    ok("G3a running=true", r.get("running") is True)
    ok("G3b stale=false / finished=false",
       r.get("stale") is False and r.get("finished") is False)
    ok("G3c done=2740 / total=5030", r.get("done") == 2740 and r.get("total") == 5030)
    ok("G3d pct=54.5（= round(2740*100/5030, 1)）", r.get("pct") == 54.5, str(r.get("pct")))
    ok("G3e pct 与公式一致", r.get("pct") == round(2740 * 100.0 / 5030, 1))
    ok("G3f updatedAt 原样回传、ageSec 约 10 秒",
       isinstance(r.get("updatedAt"), str) and 0 <= (r.get("ageSec") or -1) <= 30,
       "age=%.1f" % (r.get("ageSec") or -1))

    # 边界：179 秒（还在跑）—— 证明判据是「≤180」而不是「<60」之类
    write_prog(make_prog(2740, age=179))
    r2 = server.sync_progress()
    ok("G3g 边界 179 秒仍判 running=true", r2.get("running") is True and r2.get("stale") is False,
       "age=%.1f" % (r2.get("ageSec") or -1))


def case_g4_finished():
    print("\n[G4] 今天 + done>=total → finished:true")
    write_prog(make_prog(5030, age=5))
    r = server.sync_progress()
    ok("G4a finished=true", r.get("finished") is True)
    ok("G4b running=false", r.get("running") is False)
    ok("G4c pct=100.0 / done=5030", r.get("pct") == 100.0 and r.get("done") == 5030,
       "pct=%s" % r.get("pct"))

    # finished 优先于 stale：跑完了两个小时没动也是「完成」，不是「中断」
    write_prog(make_prog(5030, age=7200))
    r2 = server.sync_progress()
    ok("G4d 跑完很久也不判 stale（finished 优先）",
       r2.get("finished") is True and r2.get("stale") is False)

    # 子集跑（--symbols）：进度文件自带 total 时按它算完成
    write_prog(make_prog(3, total=3, age=5))
    r3 = server.sync_progress()
    ok("G4e 进度文件自带 total 时按它判完成（子集跑不会永远卡在 0%）",
       r3.get("total") == 3 and r3.get("finished") is True)

    # 超额兜底：不显示 101%
    write_prog(make_prog(5031, age=5))
    r4 = server.sync_progress()
    ok("G4f done>total 时 pct 封顶 100.0（不显示 101%）",
       r4.get("pct") == 100.0 and r4.get("finished") is True)


def case_m1_stale():
    print("\n[M1] 今天 + done<total + updatedAt 在 4 分钟前 → stale:true, running:false（必红）")
    prog = make_prog(2740, age=240)
    write_prog(prog)
    r = server.sync_progress()
    ok("M1a stale=true", r.get("stale") is True, "age=%.1f" % (r.get("ageSec") or -1))
    ok("M1b running=false", r.get("running") is False)
    ok("M1c finished=false", r.get("finished") is False)
    ok("M1d 进度数字照旧给出（stale 也要能看到卡在哪）",
       r.get("done") == 2740 and r.get("pct") == 54.5)

    # 必红证明：把「180 秒判断」删掉（= 今天 done<total 一律算在跑）必须判红。
    # 用同输入跑一份 mutant，断言它给出**相反**答案 —— 说明 M1a 对这个 bug 敏感。
    def mutant_without_threshold(p):
        done = len(p["done"])
        total = p.get("total") or server.TOTAL_SYMBOLS
        return bool(str(p.get("runDate")) == TODAY and done < total)   # 不看 updatedAt

    ok("M1e 必红：删掉 180 秒判断的实现会把这份输入判成 running（说明 M1a 有鉴别力）",
       mutant_without_threshold(prog) is True and r.get("running") is False)
    ok("M1f 源码里确实在用 PROGRESS_STALE_SEC 做判断",
       "PROGRESS_STALE_SEC" in inspect.getsource(server.sync_progress))

    # 边界另一侧：181 秒必须红（否则 180 是白写的）
    write_prog(make_prog(2740, age=181))
    r2 = server.sync_progress()
    ok("M1g 边界 181 秒判 stale=true", r2.get("stale") is True and r2.get("running") is False,
       "age=%.1f" % (r2.get("ageSec") or -1))


def case_g5_failed_visible():
    print("\n[G5] failed>0 要能被前端看见（接口只给数字，文案在前端）")
    write_prog(make_prog(3000, age=5, failed=4))
    r = server.sync_progress()
    ok("G5a failed=4", r.get("failed") == 4)
    ok("G5b 仍然 running=true（有失败不等于没在跑）", r.get("running") is True)
    ok("G5c done 只算成功的 done 列表，不把 failed 混进来", r.get("done") == 3000)


def case_g6_cache():
    print("\n[G6] 缓存：mtime 变了必须立刻重算（进度条不许粘在旧值上）")
    write_prog(make_prog(100, age=5))
    r1 = server.sync_progress()
    write_prog(make_prog(200, age=5))            # 同一路径、内容与大小都变了
    r2 = server.sync_progress()
    ok("G6a 文件更新后 done 从 100 → 200（mtime 键生效）",
       r1.get("done") == 100 and r2.get("done") == 200,
       "%s → %s" % (r1.get("done"), r2.get("done")))

    # 2 秒 TTL 内重复调用不得重复解析（同一份内容必须拿到同一结果）
    r3 = server.sync_progress()
    ok("G6b 同一份文件连续调用结果一致", r3.get("done") == r2.get("done"))

    # 坏 JSON（原子替换的瞬间）：不抛错、判成 hasFile=false
    with open(PROG, "w", encoding="utf-8") as fh:
        fh.write('{"runDate": "%s", "done": [1,2' % TODAY)
    server.clear_sync_caches()
    r4 = server.sync_progress()
    ok("G6c 半截 JSON 不抛异常", isinstance(r4, dict))
    ok("G6d 半截 JSON 当作「没有可用进度」而不是瞎报在跑",
       r4.get("hasFile") is False and r4.get("running") is False and r4.get("finished") is False)


def case_g7_running_zero():
    print("\n[G7] running 且 done=0 是真实进度（前端照实显示 0/5030 · 0%）")
    write_prog(make_prog(0, age=2))
    r = server.sync_progress()
    ok("G7a running=true / done=0 / pct=0.0",
       r.get("running") is True and r.get("done") == 0 and r.get("pct") == 0.0)


# ── T: progress 里的 total 优先于 5030 常量 ─────────────────
def case_total_priority():
    print("\n[T] total 优先取 progress 里的值，缺失才回落 5030（向前兼容旧文件）")
    # T1：有 total 用它当分母
    write_prog(make_prog(2450, total=4900, age=5))
    r = server.sync_progress()
    ok("T1a total=4900（用 progress 里的值，不是常量 5030）", r.get("total") == 4900, str(r.get("total")))
    ok("T1b pct 按 4900 算 = 50.0", r.get("pct") == 50.0, str(r.get("pct")))
    ok("T1c running=true（2450 < 4900）", r.get("running") is True)

    # T2：universe 只剩 4900 只时，跑完要能判完成 —— 这正是第 5 条风险的根治
    write_prog(make_prog(4900, total=4900, age=5))
    r2 = server.sync_progress()
    ok("T2a done=4900 / total=4900 → finished=true（不会因为常量 5030 永远判不完成）",
       r2.get("finished") is True and r2.get("stale") is False)

    # T3：老进度文件没有 total 字段 → 回落 5030
    old = make_prog(2740, age=5)
    old.pop("total", None)
    write_prog(old)
    r3 = server.sync_progress()
    ok("T3a 老文件缺 total → 回落 TOTAL_SYMBOLS=5030（仅为向前兼容）",
       r3.get("total") == 5030 and r3.get("pct") == 54.5, str(r3.get("total")))
    write_prog(dict(old, total=0))
    t_zero = server.sync_progress().get("total")
    write_prog(dict(old, total="4900"))
    t_str = server.sync_progress().get("total")
    ok("T3b total 非法值（0 / 字符串）也回落 5030", t_zero == 5030 and t_str == 5030,
       "total=0→%s, total='4900'→%s" % (t_zero, t_str))


# ── P: 第五态 panelLagging（前端判定，用 node 真跑 nav.js）────
_HARNESS = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const w = {};
new Function('window', src)(w);
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = cases.map(function (c) {
  var kind = w.MiloNav.syncKind(c);
  var b = w.MiloNav.syncBadge(c, c.__opts || {});
  return { kind: kind, show: b.show, cls: b.cls, text: b.text };
});
process.stdout.write(JSON.stringify(out));
"""

NAV_JS = os.path.join(os.path.dirname(HERE), "astock-analyst", "public", "nav.js")


def _run_nav(cases, nav_path=None):
    """在 node 里跑 nav.js 的 syncKind/syncBadge（纯函数，不碰 DOM）。"""
    import subprocess
    harness = os.path.join(_TMP, "nav_harness.js")
    cpath = os.path.join(_TMP, "nav_cases.json")
    with open(harness, "w", encoding="utf-8") as fh:
        fh.write(_HARNESS)
    with open(cpath, "w", encoding="utf-8") as fh:
        json.dump(cases, fh, ensure_ascii=False)
    proc = subprocess.run(["node", harness, nav_path or NAV_JS, cpath],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("node 执行失败：%s" % (proc.stderr or proc.stdout)[:600])
    return json.loads(proc.stdout.strip())


def _lagging_case():
    return {"hasFile": True, "running": False, "finished": True, "stale": False,
            "runDate": TODAY, "done": 5030, "total": 5030, "pct": 100.0, "failed": 0,
            "updatedAt": iso_ago(5), "ageSec": 5,
            "rawMax": "2026-11-23", "adjMax": "2026-11-23", "panelMax": "2026-11-18"}


def case_panel_lagging():
    print("\n[P] 第五态 panelLagging：增量跑完但因子面板没追平，必须一直提示（不自动隐藏）")
    cases = [
        _lagging_case(),                                                 # 0 应 → panelLagging
        dict(_lagging_case(), panelMax="2026-11-23"),                     # 1 追平 → finished
        dict(_lagging_case(), panelMax=None),                             # 2 面板缺失 → finished
        dict(_lagging_case(), adjMax=None),                               # 3 行情缺失 → finished
        dict(_lagging_case(), running=True, finished=False, ageSec=5),    # 4 running 压过 lagging
        dict(_lagging_case(), stale=True, ageSec=600),                    # 5 stale 压过 lagging
        dict(_lagging_case(), panelMax="2026-11-20"),                     # 6 落后非相邻日 → panelLagging
    ]
    res = _run_nav(cases)
    ok("P1 finished 且 panelMax(11-18) < adjMax(11-23) → kind=panelLagging",
       res[0]["kind"] == "panelLagging", res[0]["kind"])
    ok("P2 文案含「因子计算中」并同时给出两个日期（用户能看出差在哪）",
       "因子计算中" in res[0]["text"] and "11-18" in res[0]["text"]
       and "11-23" in res[0]["text"], res[0]["text"])
    ok("P3 用橙色（navsync--warn）且 show=true（不显示就白加了）",
       res[0]["show"] is True and "navsync--warn" in res[0]["cls"], res[0]["cls"])
    ok("P4 面板已追平（panelMax == adjMax）→ 回到 finished，不误报",
       res[1]["kind"] == "finished" and "增量完成" in res[1]["text"], res[1]["kind"])
    ok("P5 面板日期缺失 → 判 finished（无从判断时不拦人）", res[2]["kind"] == "finished")
    ok("P6 adjMax 缺失 → 判 finished", res[3]["kind"] == "finished")
    ok("P7 优先级：running 压过 panelLagging", res[4]["kind"] == "running", res[4]["kind"])
    ok("P8 优先级：stale 压过 panelLagging", res[5]["kind"] == "stale", res[5]["kind"])
    ok("P9 落后不止一天也照报（11-20 < 11-23）", res[6]["kind"] == "panelLagging")


def case_panel_lagging_must_be_red():
    print("\n[P] 必红：把 `panelMax < adjMax` 判断删掉，P1/P2/P3 必须判红")
    with open(NAV_JS, "r", encoding="utf-8") as fh:
        src = fh.read()
    target = ("var panelBehind = !!(d.panelMax && d.adjMax && "
              "String(d.panelMax) < String(d.adjMax));")
    ok("M2a nav.js 里确实存在 `panelMax < adjMax` 判定（删掉它 → 本项先红）",
       target in src)
    if target not in src:
        return
    mutant = os.path.join(_TMP, "nav_mutant.js")
    with open(mutant, "w", encoding="utf-8") as fh:
        fh.write(src.replace(target, "var panelBehind = false;   // 变异：阈值被删"))
    res = _run_nav([_lagging_case()], nav_path=mutant)
    ok("M2b 变异体把同一份输入判成 finished（说明 P1 对「删掉阈值」敏感，不是空跑）",
       res[0]["kind"] == "finished" and "因子计算中" not in res[0]["text"], res[0]["kind"])


def case_nav_syntax():
    print("\n[P] nav.js 语法与纯函数导出")
    import subprocess
    proc = subprocess.run(["node", "--check", NAV_JS], capture_output=True, text=True, timeout=60)
    ok("P10 node --check public/nav.js 通过", proc.returncode == 0,
       (proc.stderr or "").strip()[:200])
    res = _run_nav([{"hasFile": False}])
    ok("P11 hasFile=false → kind=none 且 show=false（不许显示占位文字）",
       res[0]["kind"] == "none" and res[0]["show"] is False)


def main():
    print("=" * 78)
    print("tests/test_sync_progress_api.py — /api/sync-progress 四态语义 + 只读铁证")
    print("隔离库：%s" % ISO_DB)
    print("进度文件：%s" % PROG)
    print("=" * 78)
    cases = [
        case_isolation,
        case_route_wired,
        case_db_readonly,
        case_g1_no_file,
        case_g2_yesterday,
        case_g3_running,
        case_g4_finished,
        case_m1_stale,
        case_g5_failed_visible,
        case_g6_cache,
        case_g7_running_zero,
        case_total_priority,
        case_panel_lagging,
        case_panel_lagging_must_be_red,
        case_nav_syntax,
        case_prod_untouched,       # 放最后：跑完整套用例后再核生产文件
    ]
    for fn in cases:
        try:
            fn()
        except Exception:
            global FAIL
            FAIL += 1
            FAILS.append("%s(异常)" % fn.__name__)
            print("  [FAIL] %s 抛异常：" % fn.__name__)
            traceback.print_exc()
    rm_prog()
    print("\n" + "-" * 78)
    if FAIL:
        print("RESULT pass=%d fail=%d  失败用例：%s" % (PASS, FAIL, ", ".join(FAILS)))
    else:
        print("RESULT pass=%d fail=0  全部通过" % PASS)
    print("-" * 78)
    try:
        shutil.rmtree(_TMP, ignore_errors=True)
    except Exception:
        pass
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
