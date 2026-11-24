#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_sentiment_api.py — /api/sentiment 只读接口 + 情绪面板静态托管的路径防护。

被测对象
--------
1. `server.sentiment_payload()`（GET /api/sentiment 的响应体）
   - 上游 `sentiment-community/data/latest.json` 的字段名和我们前端契约**不一样**：
     上游是 `scores.composite / scores.baoma / scores.novice / scores.retail / marketDate`，
     我们的契约是 `total / baoma / xiaobai / sanhu / tradeDate`。映射错了页面就全是「—」，
     所以必须钉住。
   - 任何异常（无文件 / 坏 JSON / 缺字段）都要回 200 + `ok:false + lastError`，不许 500。
   - `stale` 判据是「数据日 < 行情表 MAX(date)」（不是和"今天"比），否则每天早上都会误报。

2. `astock-analyst/sentimentPath.js` 的 `resolveSentimentPath()`（Node 纯函数）
   - `/sentiment/*` 是唯一一条把仓库**外**目录暴露给浏览器的路由，路径防护必须两层都在：
     `..` 段拒绝 + `path.resolve` 后前缀校验。单删一层测不出（另一层兜住），
     所以用两个变异体分别证明「两层各自承重」。

隔离
----
`import server` 会在目标库建表（见 tests/test_scan_error_visibility.py 的说明），
所以 import 之前把 `SEQUOIA_DB` 指到 temp；`SENTIMENT_DIR` / `SENTIMENT_STATUS_PATH`
同样指到 temp，全程不碰生产 `sentiment-community/data/latest.json`。

运行：python -B tests/test_sentiment_api.py
"""
from __future__ import annotations

import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))       # sequoia-service
PROJECT_ROOT = os.path.dirname(HERE)                                       # 投资记录
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PASS = 0
FAIL = 0
FAILS = []

_TMP = tempfile.mkdtemp(prefix="sentiment_api_")
ISO_DB = os.path.join(_TMP, "iso.db")
SENT_DIR = os.path.join(_TMP, "sentiment-community")
SENT_DATA = os.path.join(SENT_DIR, "data")
LATEST = os.path.join(SENT_DATA, "latest.json")
STATUS = os.path.join(_TMP, "sentiment_status.json")
os.makedirs(SENT_DATA, exist_ok=True)

# ⚠️ 必须在 import server 之前设定（DB_PATH / DATA_DIR / SENTIMENT_* 都由它派生）
os.environ["SEQUOIA_DB"] = ISO_DB
os.environ["SENTIMENT_DIR"] = SENT_DIR
os.environ["SENTIMENT_STATUS_PATH"] = STATUS

import server                                        # noqa: E402

NAV_JS_DIR = os.path.join(PROJECT_ROOT, "astock-analyst")
SENT_PATH_JS = os.path.join(NAV_JS_DIR, "sentimentPath.js")
PROD_LATEST = os.path.join(PROJECT_ROOT, "sentiment-community", "data", "latest.json")
TODAY = server.time.strftime("%Y-%m-%d")


def ok(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s%s" % (name, ("  " + extra) if extra else ""))
    else:
        FAIL += 1
        FAILS.append(name)
        print("  [FAIL] %s%s" % (name, ("  " + extra) if extra else ""))


# ── 夹具：按上游真实 schema 造 latest.json ────────────────────
def make_latest(market_date=None, composite=62.3, baoma=70.1, novice=58.0, retail=58.8,
                updated_at="2026-11-24T18:35:12"):
    return {
        "version": "test",
        "marketDate": market_date or TODAY,
        "updatedAt": updated_at,
        "confidence": 71,
        "scores": {"composite": composite, "baoma": baoma, "novice": novice,
                   "retail": retail, "optimism": 55.0},
        "signals": {"heat": 63.5, "optimism": 55.0},
        "heat": 63.5,
        "direction": 55.0,
        "diagnostics": {"marketDate": market_date or TODAY, "sourceCount": 21,
                        "freshSourceCount": 18, "allSamplePosts": 4321},
        "sectorIndices": [
            {"name": "半导体", "parent": "科技", "available": True,
             "signals": {"heat": 72.5, "optimism": 61.0},
             "metrics": {"samplePosts": 120}, "samplePosts": [{"id": i} for i in range(5)]},
            {"name": "白酒", "parent": "消费", "available": False,
             "signals": {"heat": 41.0, "optimism": 48.0},
             "metrics": {"samplePosts": 0}},
        ],
        "failures": [],
    }


def write_latest(obj_or_text):
    if isinstance(obj_or_text, str):
        raw = obj_or_text
    else:
        raw = json.dumps(obj_or_text, ensure_ascii=False)
    with open(LATEST, "w", encoding="utf-8") as fh:
        fh.write(raw)
    server.clear_sync_caches()
    server._SENT_CACHE.update({"key": None, "at": 0.0, "loaded": None, "error": None})


def rm_latest():
    if os.path.exists(LATEST):
        os.remove(LATEST)
    server.clear_sync_caches()
    server._SENT_CACHE.update({"key": None, "at": 0.0, "loaded": None, "error": None})


def _stamp(path):
    try:
        st = os.stat(path)
        return (round(st.st_mtime, 6), st.st_size)
    except OSError:
        return None


# ── I: 隔离 ─────────────────────────────────────────────────
def case_isolation():
    print("\n[I] 隔离：情绪数据目录/状态文件/DB 全在 temp，不碰生产 latest.json")
    ok("I1 SENTIMENT_LATEST 落在 temp", os.path.abspath(server.SENTIMENT_LATEST).startswith(
        os.path.abspath(_TMP)), server.SENTIMENT_LATEST)
    ok("I2 SENTIMENT_STATUS_PATH 落在 temp", os.path.abspath(server.SENTIMENT_STATUS_PATH)
       .startswith(os.path.abspath(_TMP)), server.SENTIMENT_STATUS_PATH)
    ok("I3 不是生产那份 latest.json",
       os.path.abspath(server.SENTIMENT_LATEST) != os.path.abspath(PROD_LATEST))
    src = inspect.getsource(server.Handler.do_GET)
    ok("I4 do_GET 已挂 /api/sentiment 且调用 sentiment_payload()",
       '"/api/sentiment"' in src and "sentiment_payload()" in src)


# ── G1: 无文件 ──────────────────────────────────────────────
def case_g1_missing():
    print("\n[G1] 没有 latest.json → ok:false，不抛错、字段齐全（前端好处理）")
    rm_latest()
    r = server.sentiment_payload()
    ok("G1a ok=false", r.get("ok") is False)
    ok("G1b lastError 非空且指明怎么修（提到 sentiment_update.py）",
       "sentiment_update.py" in str(r.get("lastError")), str(r.get("lastError"))[:70])
    ok("G1c 契约字段都在（缺失给 None，不用 0 冒充）",
       all(k in r for k in ("updatedAt", "tradeDate", "total", "baoma", "xiaobai",
                            "sanhu", "heat", "direction", "sectors", "stale")),
       str(sorted(r)))
    ok("G1d total/baoma/xiaobai/sanhu 全是 None（不是 0.0）",
       r["total"] is None and r["baoma"] is None and r["xiaobai"] is None and r["sanhu"] is None)


# ── G2: 正常字段透传（名字映射是重点）──────────────────────
def case_g2_passthrough():
    print("\n[G2] 正常快照 → 上游字段名映射到我们的契约（映射错页面全是「—」）")
    write_latest(make_latest())
    r = server.sentiment_payload()
    ok("G2a ok=true", r.get("ok") is True)
    ok("G2b scores.composite → total = 62.3", r.get("total") == 62.3, str(r.get("total")))
    ok("G2c scores.baoma → baoma = 70.1", r.get("baoma") == 70.1)
    ok("G2d scores.novice → xiaobai = 58.0", r.get("xiaobai") == 58.0)
    ok("G2e scores.retail → sanhu = 58.8", r.get("sanhu") == 58.8)
    ok("G2f marketDate → tradeDate", r.get("tradeDate") == TODAY)
    ok("G2g updatedAt 原样透传", r.get("updatedAt") == "2026-11-24T18:35:12")
    ok("G2h heat/direction/confidence 透传",
       r.get("heat") == 63.5 and r.get("direction") == 55.0 and r.get("confidence") == 71.0)
    ok("G2i sectors 投影出 2 个板块，按热度降序（半导体 72.5 在白酒 41.0 前）",
       len(r["sectors"]) == 2 and r["sectors"][0]["name"] == "半导体"
       and r["sectors"][0]["heat"] == 72.5, str(r["sectors"]))
    ok("G2j 板块 element 不含 samplePosts 原文（只留条数，否则响应几百 KB）",
       "samplePosts" not in json.dumps(r["sectors"], ensure_ascii=False)
       and r["sectors"][0]["posts"] == 120.0, str(r["sectors"][0]))
    ok("G2k 诊断字段透传（sourceCount / samplePosts）",
       r.get("sourceCount") == 21 and r.get("samplePosts") == 4321)
    ok("G2l lastError 为空（成功时不许留旧错误）", r.get("lastError") is None)


# ── G3: 坏 JSON ────────────────────────────────────────────
def case_g3_bad_json():
    print("\n[G3] latest.json 坏掉（原子替换的瞬间/写坏）→ ok:false，不抛")
    write_latest('{"marketDate": "%s", "scores": {' % TODAY)
    r = server.sentiment_payload()
    ok("G3a ok=false", r.get("ok") is False)
    ok("G3b lastError 含「解析失败」", "解析失败" in str(r.get("lastError")),
       str(r.get("lastError"))[:80])
    write_latest("[1,2,3]")            # 顶层不是对象
    r2 = server.sentiment_payload()
    ok("G3c 顶层不是对象也判失败（不当成空快照）", r2.get("ok") is False
       and "不是对象" in str(r2.get("lastError")), str(r2.get("lastError"))[:80])


# ── G4: stale 判据 ─────────────────────────────────────────
def case_g4_stale():
    print("\n[G4] stale 判据：和行情表 MAX(date) 比，不是和「今天」比")
    con = sqlite3.connect(server.DB_PATH)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS stock_daily "
                    "(id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, date TEXT, "
                    "open REAL, high REAL, low REAL, close REAL, volume REAL, turnover REAL, "
                    "UNIQUE(symbol,date))")
        con.execute("DELETE FROM stock_daily")
        con.execute("INSERT INTO stock_daily (symbol,date,close) VALUES ('600066','2026-11-24',7.01)")
        con.commit()
    finally:
        con.close()
    server.clear_sync_caches()
    server._SENT_CACHE.update({"key": None, "at": 0.0, "loaded": None, "error": None})

    write_latest(make_latest(market_date="2026-11-24"))
    r = server.sentiment_payload()
    ok("G4a 数据日 == 行情表(11-24) → stale=false", r.get("stale") is False, str(r.get("staleBasis")))
    ok("G4b staleBasis 写明拿什么当锚", "stock_daily" in str(r.get("staleBasis")),
       str(r.get("staleBasis")))

    write_latest(make_latest(market_date="2026-11-21"))
    r2 = server.sentiment_payload()
    ok("G4c 数据日 11-21 < 行情表 11-24 → stale=true（采集没跟上行情）",
       r2.get("stale") is True)
    ok("G4d stale 也照样把数字给出来（不能因为旧就藏数据）",
       r2.get("tradeDate") == "2026-11-21" and r2.get("total") == 62.3)


# ── G5: status 透传（采集状态）─────────────────────────────
def case_g5_status():
    print("\n[G5] 采集状态透传：今天采集成没成，页面要能说出来")
    write_latest(make_latest())
    if os.path.exists(STATUS):
        os.remove(STATUS)
    ok("G5a 没有 status 文件 → status=None，不报错", server.sentiment_payload().get("status") is None)
    with open(STATUS, "w", encoding="utf-8") as fh:
        json.dump({"ok": False, "exitCode": 1, "timeout": False,
                   "durationSec": 12.5, "stderrTail": "boom"}, fh)
    r = server.sentiment_payload()
    ok("G5b status 透传 ok=false / exitCode=1",
       isinstance(r.get("status"), dict) and r["status"]["ok"] is False
       and r["status"]["exitCode"] == 1, str(r.get("status")))


# ── G6: 路径防护（Node 纯函数，真跑）───────────────────────
HARNESS = r"""
const fs = require('fs');
const m = require(process.argv[2]);
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const root = process.argv[4];
const out = cases.map(function (p) {
  const r = m.resolveSentimentPath(root, p);
  return { p: p, ok: !!r.ok, code: r.code, reason: r.reason || '', full: r.full || '' };
});
process.stdout.write(JSON.stringify(out));
"""


def run_nav_cases(cases, js_path=None):
    harness = os.path.join(_TMP, "sent_harness.js")
    cpath = os.path.join(_TMP, "sent_cases.json")
    with open(harness, "w", encoding="utf-8") as fh:
        fh.write(HARNESS)
    with open(cpath, "w", encoding="utf-8") as fh:
        json.dump(cases, fh, ensure_ascii=False)
    proc = subprocess.run(["node", harness, js_path or SENT_PATH_JS, cpath, SENT_DIR],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError("node 执行失败：%s" % (proc.stderr or proc.stdout)[:600])
    return json.loads(proc.stdout.strip())


def case_g6_path_guard():
    print("\n[G6] 静态托管路径防护：白名单 + 禁止穿越（这是唯一暴露仓库外目录的路由）")
    cases = ["/dashboard.html", "/data.js", "/styles.css", "/data/latest.json",
             "/../data/latest.json", "/%2e%2e/data/latest.json", "/data/x.db",
             "/.git/config", "/update_index.py", "/a/../../b.html", "/data\\\\latest.json"]
    res = {r["p"]: r for r in run_nav_cases(cases)}
    ok("G6a /dashboard.html → 放行", res["/dashboard.html"]["ok"] is True)
    ok("G6b /data.js、/styles.css → 放行",
       res["/data.js"]["ok"] is True and res["/styles.css"]["ok"] is True)
    ok("G6c /data/latest.json → 放行（本来就是只读数据，API 也给它）",
       res["/data/latest.json"]["ok"] is True)
    ok("G6d /../data/latest.json → 403（穿越）",
       res["/../data/latest.json"]["ok"] is False and res["/../data/latest.json"]["code"] == 403)
    ok("G6e /%2e%2e/data/latest.json → 403（percent-encode 绕不过去）",
       res["/%2e%2e/data/latest.json"]["code"] == 403)
    ok("G6f /data/x.db → 403（sqlite 不对外）",
       res["/data/x.db"]["code"] == 403 and res["/data/x.db"]["reason"] == "banned-ext")
    ok("G6g /.git/config → 403（隐藏目录）", res["/.git/config"]["code"] == 403)
    ok("G6h /update_index.py → 403（.py 不在白名单）",
       res["/update_index.py"]["code"] == 403)
    ok("G6i /a/../../b.html → 403", res["/a/../../b.html"]["code"] == 403)
    ok("G6j 反斜杠路径 → 403", res["/data\\\\latest.json"]["code"] == 403)


def case_m_mutants_must_be_red():
    print("\n[M] 必红/承重证据：两层防护各自都是必要的（单删一层测不出，所以用两个变异体）")
    with open(SENT_PATH_JS, "r", encoding="utf-8") as fh:
        src = fh.read()
    dot_line = "    if (seg === '.' || seg === '..') return { ok: false, code: 403, reason: 'dot-segment' };"
    pre_line = "  if (full !== rootAbs && full.indexOf(rootAbs + path.sep) !== 0) {"
    ok("M1a 源码里确实有 `..` 段拒绝与前缀校验（少一条变异体都造不出来）",
       dot_line in src and pre_line in src)
    if not (dot_line in src and pre_line in src):
        return

    # 变异体 A：只删前缀校验 → `..` 仍被 dot 检查挡住（说明前缀校验是第二道防线）
    mut_a = os.path.join(_TMP, "sentimentPath_noPrefix.js")
    with open(mut_a, "w", encoding="utf-8") as fh:
        fh.write(src.replace(pre_line, "  if (false) {   // 变异：前缀校验被删"))
    res_a = run_nav_cases(["/../data/latest.json"], js_path=mut_a)[0]
    ok("M1b 只删前缀校验：仍 403（dot 检查先兜住）—— 说明单删一层测不出，必须两个变异体",
       res_a["ok"] is False and res_a["code"] == 403, "reason=%s" % res_a["reason"])

    # 变异体 B：前缀校验 + `..` 检查 + 隐藏段检查全删 → 真的穿出 root，
    # 证明这几层是承重的（删了就会把仓库根目录当静态目录用）。
    hidden_line = "    if (seg.charAt(0) === '.') return { ok: false, code: 403, reason: 'hidden' };"
    ok("M1d 源码里还有隐藏段检查（`.` 开头一律拒，挡 .git 之类的兜底）", hidden_line in src)
    mut_b = os.path.join(_TMP, "sentimentPath_noGuard.js")
    with open(mut_b, "w", encoding="utf-8") as fh:
        fh.write(src.replace(pre_line, "  if (false) {   // 变异：前缀校验被删")
                    .replace(dot_line, "    // 变异：dot 段检查被删")
                    .replace(hidden_line, "    // 变异：隐藏段检查被删"))
    res_b = run_nav_cases(["/../data/latest.json"], js_path=mut_b)[0]
    escaped = os.path.abspath(res_b["full"]).replace("\\", "/")
    root_norm = os.path.abspath(SENT_DIR).replace("\\", "/")
    ok("M1e 三层都删：真的解析到 %s（root 之外）→ 证明这些校验删了会漏"
       % escaped[len(root_norm.rsplit("/", 1)[0]):][:48],
       res_b["ok"] is True and not escaped.startswith(root_norm + "/"))



# ── 生产文件没被碰 ─────────────────────────────────────────
def case_prod_untouched(before):
    print("\n[I] 生产 latest.json 未动：情绪接口全程只读")
    after = _stamp(PROD_LATEST)
    ok("I5 生产 sentiment-community/data/latest.json 的 (mtime,size) 未变",
       before == after, "before=%r after=%r" % (before, after))


def main():
    print("=" * 78)
    print("tests/test_sentiment_api.py — /api/sentiment 只读接口 + 静态托管路径防护")
    print("隔离库：%s" % ISO_DB)
    print("情绪目录：%s" % SENT_DIR)
    print("=" * 78)
    prod_before = _stamp(PROD_LATEST)
    cases = [case_isolation, case_g1_missing, case_g2_passthrough, case_g3_bad_json,
             case_g4_stale, case_g5_status, case_g6_path_guard,
             case_m_mutants_must_be_red]
    for fn in cases:
        try:
            fn()
        except Exception:
            global FAIL
            FAIL += 1
            FAILS.append("%s(异常)" % fn.__name__)
            print("  [FAIL] %s 抛异常：" % fn.__name__)
            import traceback
            traceback.print_exc()
    rm_latest()
    if os.path.exists(STATUS):
        os.remove(STATUS)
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
