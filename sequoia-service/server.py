#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sequoia-service/server.py — Sequoia-X 伴侣服务 HTTP API

把 Sequoia-X 的 DataEngine + 7 个选股策略封装成一个本地 HTTP 服务，
供 astock-analyst (Node) 调用。仅复用 Sequoia-X 已有依赖（pandas / pydantic-settings
/ python-dotenv / rich / baostock），不引入 Web 框架。

启动：python server.py
默认端口 8791，可用环境变量 SEQUOIA_PORT / SEQUOIA_DB 覆盖。

接口：
  GET  /api/health               -> 服务与数据健康状态
  GET  /api/strategies           -> 策略元信息列表
  POST /api/scan?name=all|<key>  -> 运行策略，返回命中（含最新价/涨跌/耗时），缓存 scan_results.json
  GET  /api/results              -> 最近一次扫描缓存
  GET  /api/sync-progress        -> 当日增量（配对写两表）实时进度，供页面顶部徽标轮询
  GET  /api/sentiment            -> 散户社区情绪面板（只读，观察用；不进因子链）
  POST /api/backtest?days=&hold=&sample= -> 轻量回测（后台），算各策略 胜率/均收益
  GET  /api/backtest/results     -> 回测结果缓存
  POST /api/backfill             -> 触发 baostock 全市场回填（后台长任务）

仅本地访问，不做鉴权。
"""
import os
import sys
import json
import time
import datetime
import threading
import sqlite3
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Sequoia-X 的 Settings 必填 feishu_webhook_url；伴侣服务不需要飞书，给占位
os.environ.setdefault("FEISHU_WEBHOOK_URL", "http://localhost/none")
# 伴侣服务默认离线快扫：跳过海龟策略的实时 baostock 流通市值查询
os.environ.setdefault("SEQUOIA_SKIP_LIVE_CAPS", "1")

from sequoia_x.core.config import Settings
from sequoia_x.data.engine import DataEngine
from sequoia_x.strategy.base import BaseStrategy  # noqa: F401
from sequoia_x.strategy.turtle_trade import TurtleTradeStrategy
from sequoia_x.strategy.ma_volume import MaVolumeStrategy
from sequoia_x.strategy.high_tight_flag import HighTightFlagStrategy
from sequoia_x.strategy.limit_up_shakeout import LimitUpShakeoutStrategy
from sequoia_x.strategy.uptrend_limit_down import UptrendLimitDownStrategy
from sequoia_x.strategy.rps_breakout import RpsBreakoutStrategy
from sequoia_x.strategy.private_placement import PrivatePlacementStrategy

PORT = int(os.environ.get("SEQUOIA_PORT", "8791"))
DB_PATH = os.environ.get("SEQUOIA_DB", os.path.join(HERE, "data", "sequoia_v2.db"))
DATA_DIR = os.path.dirname(DB_PATH)
RESULTS_PATH = os.path.join(DATA_DIR, "scan_results.json")
PROGRESS_PATH = os.path.join(DATA_DIR, "backfill_progress.json")
BACKTEST_PATH = os.path.join(DATA_DIR, "backtest_results.json")

# 增量断点续传文件：路径规则 = 目标库路径 + ".incr_progress.json"
# （唯一写入方是 rebuild_daily.py → progress_path_for()，本模块只读）。
# 跟着 SEQUOIA_DB 走，隔离库/生产库各看各的，永远不会读到别人那份。
INCR_PROGRESS_PATH = (os.environ.get("SEQUOIA_INCR_PROGRESS")
                      or DB_PATH + ".incr_progress.json")

# 增量总数：全市场 A 股 5030 只（来源 rebuild_daily.FULL_SYMBOLS，与
# docs/价格数据缺陷诊断.md §5 一致）。这里是**常量**而不是 COUNT(DISTINCT symbol)：
# 那条 SQL 在 710 万行的生产库上要扫全表（实测约 14 秒），而 /api/sync-progress
# 每 5 秒就被前端拉一次 —— 看进度绝不能比增量本身还慢。
TOTAL_SYMBOLS = 5030

# 进度文件「多久没更新就算进程已停」。rebuild_daily 每 20 票落一次盘（实测约 18 秒），
# 180 秒 = 连续 10 次都没落盘，只可能是进程被杀/崩了，而不是「正在抓一只很慢的票」。
PROGRESS_STALE_SEC = 180.0

# 写生产声明（供 tests/isolation_scan.py 默认拒绝校验）。
# 每条理由必须说明「为什么它不能隔离」，含糊理由会被判红。
# 注意：DB_PATH 这 6 处全是 SELECT（读路径），写能力是 sqlite3.connect 的静态误报；
# 真正的写只有 RESULTS_PATH / BACKTEST_PATH 两处。
__WRITE_PROD__ = (
    ("load_names", "DB_PATH",
     "只读路径：SELECT symbol_meta 填名称缓存，写能力来自 sqlite3.connect 的误报；"
     "本模块是 HTTP 应用服务、无 --db 形参、库由 SEQUOIA_DB 指定，不可隔离"),
    ("_sample_dates", "DB_PATH",
     "只读路径：SELECT DISTINCT date 抽回测样本日，写能力来自 sqlite3.connect 的误报；"
     "本模块是 HTTP 应用服务、无 --db 形参，不可隔离"),
    ("do_backtest", "DB_PATH",
     "只读路径：`with sqlite3.connect(DB_PATH) as src, sqlite3.connect(tmp) as dst` 里 "
     "DB_PATH 只作 src 做 SELECT，CREATE/INSERT 全落在 tempfile 临时库（已归 EXEMPT）；"
     "写能力来自 sqlite3.connect 的误报，本模块是 HTTP 应用服务、无 --db 形参，不可隔离"),
    ("do_GET", "DB_PATH",
     "只读路径：/api/backfill/progress 与 /api/kline/latest 只做 SELECT，"
     "写能力来自 sqlite3.connect 的误报；本模块是 HTTP 应用服务、无 --db 形参，不可隔离"),
    ("health", "DB_PATH",
     "只读路径：/health 取 MAX(date) 报新鲜度，写能力来自 sqlite3.connect 的误报；"
     "本模块是 HTTP 应用服务、无 --db 形参，不可隔离"),
    ("do_scan", "RESULTS_PATH",
     "扫描结果 data/scan_results.json：页面直接静态读这个文件，必须落在生产 data 目录"
     "才与 DB_PATH 同源；本模块是 HTTP 应用服务、无 --db 形参、不在 pipeline 调用图内，不可隔离"),
    ("do_backtest", "BACKTEST_PATH",
     "回测结果 data/backtest_results.json：页面直接静态读这个文件，必须落在生产 data 目录"
     "才与 DB_PATH 同源；本模块是 HTTP 应用服务、无 --db 形参、不在 pipeline 调用图内，不可隔离"),
)

# 策略注册表： (key, class, 显示名, 分组, 说明)
STRATEGY_REGISTRY = [
    ("ma_volume", MaVolumeStrategy, "均线放量突破", "趋势与突破", "均线多头 + 放量突破"),
    ("turtle", TurtleTradeStrategy, "海龟突破", "趋势与突破", "20日新高 + 成交额过亿 + 阳线防诱多"),
    ("high_tight_flag", HighTightFlagStrategy, "高窄旗形", "趋势与突破", "高而窄的旗形整理突破"),
    ("limit_up_shakeout", LimitUpShakeoutStrategy, "涨停洗盘", "趋势与突破", "涨停洗盘回踩确认"),
    ("uptrend_limit_down", UptrendLimitDownStrategy, "上升跌停反包", "超跌与反转", "上升趋势中的跌停反包"),
    ("rps_breakout", RpsBreakoutStrategy, "欧奈尔RPS突破", "趋势与突破", "RPS相对强度突破"),
    ("private_placement", PrivatePlacementStrategy, "定增套利", "超跌与反转", "定向增发事件驱动"),
]

_lock = threading.Lock()

# 手工扫描的单飞锁（非阻塞）。`POST /api/scan` 是同步跑全市场 7 策略，
# 一次 2~11 分钟；前端等不到结果就会再点一次，而旧实现**每点一次就起一份完整计算**，
# 并发几份就能把 CPU 打满、越跑越慢，表现就是「一直在扫描」。
# 所以这里只允许一份在跑：拿不到锁立刻回 busy，绝不排队、绝不重复计算。
_SCAN_LOCK = threading.Lock()
_SCAN_STATE = {"startedAt": 0.0, "name": None}

settings = Settings(db_path=DB_PATH, feishu_webhook_url="http://localhost/none")
engine = DataEngine(settings)

from scheduler import Scheduler  # noqa: E402

SCHEDULER = Scheduler()


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def get_quote(symbol):
    """返回最新价、昨收、涨跌幅、最新日期"""
    try:
        df = engine.get_ohlcv(symbol)
        if df is None or len(df) < 2:
            return None
        last = df.iloc[-1]
        prev = df.iloc[-2]
        close = float(last["close"])
        pclose = float(prev["close"])
        pct = (close - pclose) / pclose * 100 if pclose else 0.0
        return {
            "symbol": symbol,
            "last": round(close, 2),
            "prev_close": round(pclose, 2),
            "pct": round(pct, 2),
            "date": str(last["date"]),
        }
    except Exception:
        return None


_NAME_CACHE = None


def load_names():
    """代码 -> 名称映射（symbol_meta 表；真实回填库没有该表时返回空字典）"""
    global _NAME_CACHE
    if _NAME_CACHE is not None:
        return _NAME_CACHE
    _NAME_CACHE = {}
    try:
        con = sqlite3.connect(DB_PATH)
        for sym, nm in con.execute("SELECT symbol, name FROM symbol_meta"):
            if nm:
                _NAME_CACHE[str(sym)] = str(nm)
        con.close()
    except Exception:
        pass
    return _NAME_CACHE


# 「宽松模式」只对条件过严的策略生效：默认参数（Sequoia-X 原版）保持不动，
# 用户主动点「放宽」才用这组阈值，页面上会标明放宽了什么。
RELAX_PRESET = {
    "high_tight_flag": {
        "momentum_ratio": 1.45,      # 40日高低比 1.6 -> 1.45
        "consolidation_ratio": 1.18,  # 10日振幅 1.15 -> 1.18
        "high_level_ratio": 0.62,     # 高位 0.80 -> 0.62
        "shrink_ratio": 0.85,         # 缩量 0.60 -> 0.85
    },
}


def run_one(strategy_cls, overrides=None):
    st = strategy_cls(engine=engine, settings=settings)
    for k, v in (overrides or {}).items():
        try:
            setattr(st, k, v)
        except Exception:
            pass
    t0 = time.time()
    selected = st.run()
    cost = round(time.time() - t0, 2)
    names = load_names()
    picks = []
    for sym in selected:
        nm = names.get(str(sym), "")
        q = get_quote(sym)
        if q:
            picks.append({"symbol": sym, "name": nm, "last": q["last"], "pct": q["pct"], "date": q["date"]})
        else:
            picks.append({"symbol": sym, "name": nm, "last": None, "pct": None, "date": None})
    return picks, cost


def do_scan(name="all", relaxed=False):
    result = {"time": _now(), "mode": name, "relaxed": bool(relaxed), "strategies": [], "total": 0}
    if name == "all":
        targets = [(m[0], m[1]) for m in STRATEGY_REGISTRY]
    else:
        targets = [(m[0], m[1]) for m in STRATEGY_REGISTRY if m[0] == name]
    for key, cls in targets:
        meta = next(m for m in STRATEGY_REGISTRY if m[0] == key)
        ov = RELAX_PRESET.get(key) if relaxed else None
        try:
            picks, cost = run_one(cls, ov)
            item = {
                "key": key, "name": meta[2], "group": meta[3], "desc": meta[4],
                "count": len(picks), "cost": cost, "picks": picks,
            }
            if ov:
                item["relaxed_params"] = ov
            result["strategies"].append(item)
            result["total"] += len(picks)
        except Exception as exc:
            result["strategies"].append({
                "key": key, "name": meta[2], "group": meta[3], "desc": meta[4],
                "count": 0, "cost": 0, "picks": [], "error": str(exc),
            })
    # 汇总"部分策略异常"：前端 strategy.html 的状态行读的是**结果级** `res.error`
    # （行内文案读的是 item 级 `s["error"]`）。只往 item 里塞 error、不设这一位，
    # 页面就只会在行内说"执行异常"，总行仍旧写"共命中 N 只"，用户会以为全跑通了。
    # 必须在写 RESULTS_PATH **之前**赋值，否则落盘文件里没有这个字段。
    errored = [s["name"] for s in result["strategies"] if s.get("error")]
    if errored:
        result["error"] = True
        result["errorStrategies"] = errored   # 便于日志/排查，前端不用读
    with _lock:
        with open(RESULTS_PATH, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
    return result


def _sample_dates(n=15):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT DISTINCT date FROM stock_daily ORDER BY date DESC LIMIT ?",
            (n * 3,),
        ).fetchall()
    dates = [r[0] for r in rows]
    if len(dates) > n:
        step = len(dates) // n
        dates = dates[::step][:n]
    return sorted(dates)


def do_backtest(days=60, hold=5, sample=15):
    dates = _sample_dates(sample)
    if not dates:
        return {"error": "no data"}
    with sqlite3.connect(DB_PATH) as conn:
        full = conn.execute("SELECT symbol, date, close FROM stock_daily").fetchall()
    hist = {}
    for sym, d, c in full:
        hist.setdefault(sym, []).append((d, float(c)))
    for sym in hist:
        hist[sym].sort()

    out = {"time": _now(), "sample_dates": len(dates), "hold": hold, "strategies": []}
    for key, cls, disp, group, desc in STRATEGY_REGISTRY:
        wins = 0
        total = 0
        sum_ret = 0.0
        err = None
        for cutoff in dates:
            tmp = os.path.join(tempfile.gettempdir(), f"seq_tmp_{key}_{cutoff}.db")
            if os.path.exists(tmp):
                os.remove(tmp)
            try:
                with sqlite3.connect(DB_PATH) as src, sqlite3.connect(tmp) as dst:
                    dst.execute(
                        "CREATE TABLE stock_daily (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, "
                        "volume REAL, turnover REAL, UNIQUE(symbol,date))"
                    )
                    cur = src.execute(
                        "SELECT symbol,date,open,high,low,close,volume,turnover "
                        "FROM stock_daily WHERE date<=?",
                        (cutoff,),
                    )
                    dst.executemany(
                        "INSERT OR IGNORE INTO stock_daily"
                        "(symbol,date,open,high,low,close,volume,turnover) VALUES(?,?,?,?,?,?,?,?)",
                        cur.fetchall(),
                    )
                eng = DataEngine(Settings(db_path=tmp, feishu_webhook_url="x"))
                st = cls(engine=eng, settings=settings)
                sig = st.run()
            except Exception as exc:
                err = str(exc)
                sig = []
            finally:
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass
            for sym in sig:
                series = hist.get(sym)
                if not series:
                    continue
                future = [c for (d, c) in series if d > cutoff]
                if len(future) <= hold:
                    continue
                base = future[0]
                target = future[hold]
                ret = (target - base) / base * 100
                total += 1
                sum_ret += ret
                if ret > 0:
                    wins += 1
        win_rate = round(wins / total * 100, 1) if total else None
        avg_ret = round(sum_ret / total, 2) if total else None
        out["strategies"].append({
            "key": key, "name": disp, "group": group,
            "win_rate": win_rate, "avg_return": avg_ret, "samples": total,
            "error": err,
        })
    with _lock:
        with open(BACKTEST_PATH, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
    return out


def backfill():
    try:
        syms = engine.get_all_symbols()
        engine.backfill(syms)
        print(f"[sequoia-service] 回填完成，共 {len(syms)} 只")
    except Exception as exc:
        print(f"[sequoia-service] 回填失败: {exc}")


# ---- 增量实时进度（只读）----
# 三个缓存的目的都只有一个：让「看进度」永远比「跑增量」便宜。
#   · 进度文件 478KB / 每 5 秒被拉一次（且有 N 个页面同时开着）→ 按 mtime 做 2 秒缓存；
#   · 两张 710 万行表的 MAX(date) 合计约 0.76 秒 → 按库文件 mtime 缓存，写库时自动失效。
# 两个缓存都只用 mtime 做键，不设「过期时间当真理」：文件没变就复用，变了立刻重算，
# 因此绝不会出现「进度卡在旧值」这种比没有进度条更坏的体验。
_PROG_CACHE = {"key": None, "at": 0.0, "loaded": None}
_PROG_CACHE_TTL = 2.0
_MAXDATE_CACHE = {"key": None, "data": None}


def _file_stamp(path):
    """(mtime, size) 或 None（文件不存在/无权限）。用于构造缓存键。"""
    try:
        st = os.stat(path)
        return (st.st_mtime, st.st_size)
    except OSError:
        return None


def clear_sync_caches():
    """清掉两个读缓存。生产靠 mtime 自动失效；测试需要「刚写完立刻读到」时显式调一下。"""
    _PROG_CACHE.update({"key": None, "at": 0.0, "loaded": None})
    _MAXDATE_CACHE.update({"key": None, "data": None})


def read_incr_progress(path=None):
    """读增量 progress 文件。

    Returns:
        (prog 或 None, (mtime, size) 或 None)。文件不存在/坏 JSON 一律返回 None，
        **不抛异常** —— 前端每 5 秒拉一次，接口不能因为文件正被原子替换就 500。
    """
    path = path or INCR_PROGRESS_PATH
    stamp = _file_stamp(path)
    if stamp is None:
        return None, None
    key = (path, stamp[0], stamp[1])
    now = time.time()
    if _PROG_CACHE["key"] == key and (now - _PROG_CACHE["at"]) < _PROG_CACHE_TTL:
        return _PROG_CACHE["loaded"], stamp
    prog = None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            prog = data
    except Exception:
        prog = None   # 原子替换的瞬间可能出现半截文件，下一次轮询就好了
    _PROG_CACHE.update({"key": key, "at": now, "loaded": prog})
    return prog, stamp


def table_max_dates(db_path=None):
    """三张表的 MAX(date)；任一失败给 None（**不抛错、不用 0 冒充、不用今天冒充**）。

    连接一律 `?mode=ro`：服务运行期绝不能因为「看进度」而在生产库上开写事务
    （写连接会创建 -wal/-shm，等同改动了生产目录）。

    缓存键 = (库路径, 库文件 mtime, -wal 文件 mtime)。增量每 20 票 commit 一次，
    WAL 模式下 mtime 变化落在 -wal 上，所以两个都要进键，否则缓存会把旧日期一直喂回来。
    """
    db_path = db_path or DB_PATH
    key = (db_path, _file_stamp(db_path), _file_stamp(db_path + "-wal"))
    cached = _MAXDATE_CACHE["data"]
    if _MAXDATE_CACHE["key"] == key and cached is not None:
        return cached
    out = {"stock_daily": None, "stock_daily_adj": None, "factor_panel": None}
    if key[1] is not None:
        conn = None
        try:
            # uri=True + mode=ro：只读打开，不建库、不建 -wal/-shm、不开写事务。
            # 反斜杠统一换成正斜杠再 percent-encode，Windows 路径 + 中文目录都稳。
            posix = os.path.abspath(db_path).replace(os.sep, "/")
            uri = "file:%s?mode=ro" % quote(posix, safe="/:")
            conn = sqlite3.connect(uri, uri=True, timeout=5)
            for tbl in list(out):
                try:
                    row = conn.execute("SELECT MAX(date) FROM %s" % tbl).fetchone()
                    val = row[0] if row else None
                    out[tbl] = str(val) if val else None
                except Exception:
                    out[tbl] = None   # 表不存在 → null，不要让整个接口陪葬
        except Exception:
            out = {"stock_daily": None, "stock_daily_adj": None, "factor_panel": None}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    _MAXDATE_CACHE.update({"key": key, "data": out})
    return out


def _age_seconds(ts, fallback_mtime=None):
    """updatedAt 距现在多少秒；解析不出来就用文件 mtime 兜底。都拿不到给 None。

    updatedAt 是 `datetime.now().isoformat(timespec="seconds")` 的本地朴素时间。
    """
    if isinstance(ts, str) and ts.strip():
        try:
            dt = datetime.datetime.fromisoformat(ts.strip())
            if dt.tzinfo is not None:
                dt = dt.astimezone().replace(tzinfo=None)
            return max(0.0, (datetime.datetime.now() - dt).total_seconds())
        except Exception:
            pass
    if fallback_mtime:
        try:
            return max(0.0, time.time() - float(fallback_mtime))
        except Exception:
            return None
    return None


def sync_progress():
    """GET /api/sync-progress 的响应体（纯只读，任何异常都不抛给调用方）。

    状态语义（写死，不要自创）：
      * 无进度文件              → running=False, finished=False, hasFile=False
      * runDate != 今天         → running=False, finished=False（昨天的记录不算在跑）
      * 今天 且 done >= total   → finished=True,  running=False
      * 今天 且 done <  total   → updatedAt 距今 ≤180s → running=True
                                  超过 180s            → running=False, stale=True
    """
    prog, stamp = read_incr_progress()
    res = {
        "hasFile": prog is not None,
        "running": False,
        "finished": False,
        "stale": False,
        "runDate": None,
        "done": 0,
        "total": TOTAL_SYMBOLS,
        "pct": 0.0,
        "failed": 0,
        "updatedAt": None,
        "ageSec": None,
        "rawMax": None,
        "adjMax": None,
        "panelMax": None,
    }
    # 三表截止日与「有没有进度文件」无关，永远尽力给（拿不到就是 null）
    mx = table_max_dates()
    res["rawMax"] = mx.get("stock_daily")
    res["adjMax"] = mx.get("stock_daily_adj")
    res["panelMax"] = mx.get("factor_panel")
    if prog is None:
        return res

    done_list = prog.get("done")
    if isinstance(done_list, list):
        done = len(done_list)
    else:
        upd = prog.get("updated")
        done = len(upd) if isinstance(upd, list) else 0
    failed_list = prog.get("failed")
    failed = len(failed_list) if isinstance(failed_list, list) else 0
    total = TOTAL_SYMBOLS
    declared = prog.get("total")
    if isinstance(declared, int) and declared > 0:
        # 优先用进度文件里的 total（= 今日计划票数，由 rebuild_daily 写入）。
        # 它才是「跑完了没有」的正确分母：universe 少于 5030（退市/停牌）时
        # done 永远到不了 5030，用常量会把「跑完了」误判成「疑似中断」。
        # 回落到 TOTAL_SYMBOLS 只是为了向前兼容没有该字段的旧进度文件。
        total = declared
    pct = round(done * 100.0 / total, 1) if total else 0.0
    if pct > 100.0:
        pct = 100.0     # 兜底：多跑了几只也不显示「101%」
    run_date = prog.get("runDate")
    updated_at = prog.get("updatedAt")
    age = _age_seconds(updated_at, stamp[0] if stamp else None)
    res.update({
        "runDate": run_date,
        "done": done,
        "total": total,
        "pct": pct,
        "failed": failed,
        "updatedAt": updated_at,
        "ageSec": None if age is None else round(age, 1),
    })
    if str(run_date) != time.strftime("%Y-%m-%d"):
        # 昨天的记录：既不算在跑，也谈不上「中断」（今天本来就还没开始）
        return res
    if done >= total:
        res["finished"] = True
        return res
    if age is not None and age <= PROGRESS_STALE_SEC:
        res["running"] = True
    else:
        res["stale"] = True
    return res


# ---- 散户社区情绪面板（只读，不进因子链）----
# 数据源是上游 sentiment-community（MIT，14019 行）每天跑一次采集写出的 data/latest.json。
# 这里只做三件事：读、投影成前端要的窄字段、判「是否落后于行情表」。**绝不触发采集**。
# 红线：它是 60 个交易日的全市场标量，接进 factor_panel / picks 会变成"情绪因子"，
# 那就越过了「只当观察面板」的边界 —— 谁要接先找 team-lead。
SENTIMENT_DIR = (os.environ.get("SENTIMENT_DIR")
                 or os.path.join(os.path.dirname(HERE), "sentiment-community"))
SENTIMENT_LATEST = os.path.join(SENTIMENT_DIR, "data", "latest.json")
SENTIMENT_STATUS_PATH = (os.environ.get("SENTIMENT_STATUS_PATH")
                         or os.path.join(DATA_DIR, "sentiment_status.json"))
_SENT_CACHE = {"key": None, "at": 0.0, "loaded": None, "error": None}
_SENT_CACHE_TTL = 5.0


def _num(value):
    """转 float；转不了给 None（不用 0 冒充"没有"）。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _last_workday(today_str):
    """最近的工作日（含当天）。只用星期几，与本项目 `sched_time.is_workday` 同口径。"""
    try:
        d = datetime.datetime.strptime(str(today_str)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    for _ in range(10):
        if d.weekday() < 5:
            return d.isoformat()
        d -= datetime.timedelta(days=1)
    return None


def read_sentiment_latest(path=None):
    """读最新情绪快照（5 秒 mtime 缓存）。

    Returns:
        (raw dict 或 None, 错误原因 或 None)。文件缺失/坏 JSON 都返回原因字符串，
        **不抛异常** —— 前端每 30 秒拉一次，接口不能因为上游正在原子替换就 500。
    """
    path = path or SENTIMENT_LATEST
    stamp = _file_stamp(path)
    if stamp is None:
        return None, "情绪数据尚未生成（%s 不存在），请先跑 tools/sentiment_update.py" % path
    key = (path, stamp[0], stamp[1])
    now = time.time()
    if _SENT_CACHE["key"] == key and (now - _SENT_CACHE["at"]) < _SENT_CACHE_TTL:
        return _SENT_CACHE["loaded"], _SENT_CACHE["error"]
    raw, err = None, None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            raw = data
        else:
            err = "latest.json 顶层不是对象（实际 %s）" % type(data).__name__
    except Exception as exc:
        err = "latest.json 解析失败：%s" % exc
    _SENT_CACHE.update({"key": key, "at": now, "loaded": raw, "error": err})
    return raw, err


def _project_sectors(raw):
    """板块指数投影：只留前端画表要的字段，丢掉 samplePosts（那是几百条帖子）。"""
    out = []
    items = raw.get("sectorIndices")
    if not isinstance(items, list):
        items = raw.get("sectors")
    for item in (items or []):
        if not isinstance(item, dict):
            continue
        signals = item.get("signals") if isinstance(item.get("signals"), dict) else {}
        metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
        # 样本条数：优先 metrics.samplePosts（整数），其次是顶层 samplePosts —— 后者
        # 上游给的是**帖子列表**，直接透传会让响应从几 KB 涨到几百 KB。
        posts = metrics.get("samplePosts")
        if posts is None:
            raw_posts = item.get("samplePosts")
            posts = len(raw_posts) if isinstance(raw_posts, list) else raw_posts
        out.append({
            "name": item.get("name") or item.get("label") or item.get("key"),
            # 上游叫 parentName/parentKey，早期版本叫 parent —— 三个都认，别再猜
            "parent": (item.get("parentName") or item.get("parent")
                       or item.get("parentKey") or item.get("group")),
            "available": bool(item.get("available", True)),
            "heat": _num(signals.get("heat", item.get("heat"))),
            "direction": _num(signals.get("optimism", item.get("direction"))),
            "posts": _num(posts),
        })
    out.sort(key=lambda r: (-1e9 if r.get("heat") is None else -r["heat"]))
    return out


def read_sentiment_status(path=None):
    """读采集器写的状态（tools/sentiment_update.py）。读不到给 None，不抛。"""
    path = path or SENTIMENT_STATUS_PATH
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def sentiment_payload():
    """GET /api/sentiment 的响应体。只读、不触发采集、永不 500。"""
    raw, err = read_sentiment_latest()
    status = read_sentiment_status()
    res = {
        "ok": raw is not None,
        "updatedAt": None,
        "tradeDate": None,
        "total": None,      # scores.composite  综合
        "baoma": None,      # scores.baoma      宝妈
        "xiaobai": None,    # scores.novice     小白
        "sanhu": None,      # scores.retail     散户
        "heat": None,
        "direction": None,
        "confidence": None,
        "sectors": [],
        "stale": False,
        "staleBasis": None,
        "lastError": err,
        "status": status,
        "dataPath": SENTIMENT_LATEST,
    }
    if raw is None:
        return res

    scores = raw.get("scores") if isinstance(raw.get("scores"), dict) else {}
    diagnostics = raw.get("diagnostics") if isinstance(raw.get("diagnostics"), dict) else {}
    signals = raw.get("signals") if isinstance(raw.get("signals"), dict) else {}
    trade_date = raw.get("marketDate") or diagnostics.get("marketDate")
    res.update({
        "updatedAt": raw.get("updatedAt"),
        "tradeDate": trade_date,
        "total": _num(scores.get("composite", raw.get("total"))),
        "baoma": _num(scores.get("baoma", raw.get("baoma"))),
        "xiaobai": _num(scores.get("novice", scores.get("xiaobai", raw.get("xiaobai")))),
        "sanhu": _num(scores.get("retail", scores.get("sanhu", raw.get("sanhu")))),
        "heat": _num(raw.get("heat", signals.get("heat"))),
        "direction": _num(raw.get("direction", signals.get("optimism"))),
        "confidence": _num(raw.get("confidence")),
        "sectors": _project_sectors(raw),
    })
    failures = raw.get("failures")
    res["failures"] = failures if isinstance(failures, list) else []
    res["sourceCount"] = diagnostics.get("sourceCount")
    res["freshSourceCount"] = diagnostics.get("freshSourceCount")
    res["samplePosts"] = diagnostics.get("allSamplePosts")

    # stale 判据：拿**行情表**当锚（不是日历）。数据日落后于我们已有的行情 → 这份情绪过时。
    # 用锚而不是"今天"是为了避开 17:30 发布、18:00 sync 这些时刻边界：
    # 早上 10:00 时行情表还停在昨天，情绪也是昨天 —— 那是正常，不该报 stale。
    anchor = table_max_dates().get("stock_daily")
    if anchor:
        res["staleBasis"] = "stock_daily.MAX(date)=%s" % anchor
        res["stale"] = bool(trade_date and str(trade_date)[:10] < str(anchor)[:10])
    else:
        expected = _last_workday(time.strftime("%Y-%m-%d"))
        res["staleBasis"] = "无行情表锚点，退回最近工作日=%s" % expected
        res["stale"] = bool(trade_date and expected and str(trade_date)[:10] < expected)
    return res


# ---- HTTP handler ----
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = urlparse(self.path)
        path = p.path
        if path in ("/api/health", "/api/status"):
            self._send(200, health())
        elif path == "/api/strategies":
            self._send(200, [{"key": m[0], "name": m[2], "group": m[3], "desc": m[4]} for m in STRATEGY_REGISTRY])
        elif path == "/api/results":
            self._send(200, load_json(RESULTS_PATH))
        elif path == "/api/backtest/results":
            self._send(200, load_json(BACKTEST_PATH))
        elif path == "/api/scheduler/status":
            st = SCHEDULER.status()
            st["active_runner"] = hasattr(SCHEDULER, "_scan_runner")
            self._send(200, st)
        elif path == "/api/sync-progress":
            # 当日增量实时进度（只读）。前端 nav.js 每 5 秒拉一次画顶部徽标。
            self._send(200, sync_progress())
        elif path == "/api/sentiment":
            # 散户社区情绪面板（只读，观察用，不进因子链）。任何失败都回 200 + ok:false。
            self._send(200, sentiment_payload())
        elif path == "/api/backfill/progress":
            prog = load_json(PROGRESS_PATH)
            if not prog or not prog.get("phase"):
                prog = {"phase": "idle"}
            with sqlite3.connect(DB_PATH) as conn:
                try:
                    n = conn.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
                    syms = conn.execute("SELECT COUNT(DISTINCT symbol) FROM stock_daily").fetchone()[0]
                    prog["db_rows"] = n
                    prog["db_symbols"] = syms
                except Exception:
                    pass
            self._send(200, prog)
        elif path == "/api/kline/latest":
            # 本地 K 线最新收盘：供 Node 侧做「本地库 vs 线上」新鲜度校验
            codes = [c.strip() for c in parse_qs(p.query).get("codes", [""])[0].split(",") if c.strip()]
            rows = []
            try:
                with sqlite3.connect(DB_PATH, timeout=30) as conn:
                    for c in codes[:50]:
                        r = conn.execute(
                            "SELECT date, close FROM stock_daily WHERE symbol=? ORDER BY date DESC LIMIT 1",
                            (c,)).fetchone()
                        if r:
                            rows.append({"code": c, "date": r[0], "close": float(r[1])})
                # 口径提示：本接口读 stock_daily（价格修复后为 baostock 原始价/未复权），
                # 计算价在 stock_daily_adj（hfq）。旧文案"腾讯前复权"已不成立，勿回填。
                self._send(200, {"ok": True, "rows": rows,
                                 "source": "本地SQLite（baostock 原始价/未复权）", "count": len(rows)})
            except Exception as e:
                self._send(200, {"ok": False, "rows": [], "message": str(e)})
        elif path == "/api/bs/quota":
            # baostock 访问额度与黑名单状态（官方：≤5 万次/日、禁止并发）
            try:
                import bs_guard
                self._send(200, dict(bs_guard.Guard().status(), ok=True))
            except Exception as e:
                self._send(200, {"ok": False, "message": "额度台账不可用：%s" % e})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path)
        qs = parse_qs(p.query)
        if p.path == "/api/scan":
            name = qs.get("name", ["all"])[0]
            relaxed = qs.get("relaxed", ["0"])[0].lower() in ("1", "true", "yes")
            # 单飞：同一时刻只允许一份扫描在算。返回 200 + busy 而不是 4xx，
            # 是因为 Node 反代把 `status>=400` 一律翻译成「伴侣服务不可用」，
            # 用 409 会让用户看到彻底错误的诊断文案。语义交给 `busy` 字段。
            if not _SCAN_LOCK.acquire(blocking=False):
                began = _SCAN_STATE.get("startedAt") or 0.0
                elapsed = int(time.time() - began) if began else None
                self._send(200, {
                    "ok": False,
                    "busy": True,
                    "runningName": _SCAN_STATE.get("name"),
                    "elapsedSec": elapsed,
                    "message": "扫描已在执行%s，本次未重复启动（重复点击不会加速，只会抢 CPU）"
                               % ("（已 %d 秒）" % elapsed if elapsed is not None else ""),
                })
                return
            _SCAN_STATE.update({"startedAt": time.time(), "name": name})
            try:
                self._send(200, do_scan(name, relaxed))
            finally:
                _SCAN_STATE.update({"startedAt": 0.0, "name": None})
                _SCAN_LOCK.release()
        elif p.path == "/api/backtest":
            hold = int(qs.get("hold", ["5"])[0])
            sample = int(qs.get("sample", ["15"])[0])
            threading.Thread(target=do_backtest, args=(60, hold, sample), daemon=True).start()
            self._send(202, {"status": "accepted", "message": "回测已在后台启动"})
        elif p.path == "/api/backfill":
            threading.Thread(target=backfill, daemon=True).start()
            self._send(202, {"status": "accepted", "message": "回填已在后台启动（baostock）"})
        elif p.path == "/api/scheduler/run":
            job = qs.get("job", ["sync"])[0]
            # 三个任务统一在这里登记：新增任务只加一行，不要在旁边再写一个 elif，
            # 否则「job 拼错」会静默跑到 sync 上去（原来 else 分支就是这样）。
            jobs = {
                "sync": (SCHEDULER.run_sync, "增量同步已在后台启动"),
                "scan": (SCHEDULER.run_scan, "扫描已在后台启动"),
                "factor": (lambda: SCHEDULER.run_factor(trigger="manual"),
                           "因子重算已在后台启动（全链路约 11 分钟）"),
            }
            if job not in jobs:
                self._send(400, {"ok": False, "busy": dict(SCHEDULER.busy),
                                 "message": "未知任务 %r；可选 sync / scan / factor" % job})
                return
            fn, msg = jobs[job]
            accepted = not bool(SCHEDULER.busy.get(job))
            if accepted:
                threading.Thread(target=fn, daemon=True).start()
            self._send(202, {
                "status": "accepted" if accepted else "busy",
                "accepted": accepted,
                "job": job,
                "message": msg if accepted else "%s 已在执行" % job,
                "busy": dict(SCHEDULER.busy),
            })
        elif p.path == "/api/scheduler/config":
            body = self._read_json()
            if body is None:
                self._send(400, {"ok": False, "message": "请求体需为合法 JSON"})
            else:
                cfg = SCHEDULER.save_cfg(body)
                self._send(200, {"ok": True, "config": cfg})
        else:
            self._send(404, {"error": "not found"})

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8", "ignore"))
        except Exception:
            return None

    def log_message(self, *a):
        pass


def health():
    syms, latest, mode, src = [], None, "unknown", None
    try:
        syms = engine.get_local_symbols()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute("SELECT MAX(date) FROM stock_daily").fetchone()
            latest = row[0] if row else None
            # 真实来源由 bulk_backfill 写入 meta.data_source（tencent / baostock）；
            # 没有 meta 表说明是早期 seed_demo 造的合成数据。
            try:
                r = conn.execute(
                    "SELECT value FROM meta WHERE key='data_source'"
                ).fetchone()
                src = r[0] if r else None
            except Exception:
                src = None
        if src in ("tencent", "baostock"):
            mode = "real"
        elif src:
            mode = src
        else:
            mode = "demo"
    except Exception:
        syms, latest = [], None
    return {
        "ok": True,
        "service": "sequoia-service",
        "db_path": DB_PATH,
        "symbols": len(syms),
        "latest_date": latest,
        "has_data": len(syms) > 0,
        "data_mode": mode,
        "data_source": src,
    }


def load_json(path):
    if not os.path.exists(path):
        return {"time": None, "strategies": [], "total": 0}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"time": None, "strategies": [], "total": 0}


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)

    # 定时调度：收盘后增量补数据 + 自动扫描
    try:
        SCHEDULER.set_scan_runner(do_scan)
        SCHEDULER.start()
    except Exception as exc:
        print(f"[sequoia-service] 调度器启动失败：{exc}")

    print(f"[sequoia-service] 监听 http://127.0.0.1:{PORT}  db={DB_PATH}")
    print(f"[sequoia-service] 已装策略: {', '.join(m[2] for m in STRATEGY_REGISTRY)}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        SCHEDULER.stop()
        srv.shutdown()


if __name__ == "__main__":
    main()
