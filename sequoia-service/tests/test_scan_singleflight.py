"""
tests/test_scan_singleflight.py — `POST /api/scan` 必须单飞（同一时刻只有一份计算）

复现的 2026-11-24 真实事故：
- `/api/scan` 是**同步**跑全市场 7 策略（实测单策略 27.5s，7 策略历史 133~690s）；
- 与 `/api/backtest`、`/api/backfill` 不同，它既不起后台线程，也**没有任何并发保护**；
- 前端等不到结果就再点一次，每点一次就起一份完整计算 → 多份并发把 CPU 打满、
  互相抢 GIL，越跑越慢，表现就是「一直在扫描」。实测该进程 86 分钟内消耗 8505 CPU 秒。

修复后语义：拿不到锁立刻返回 200 + `busy=true`，**不排队、不重复计算**。
用 200 而不是 409，是因为 Node 反代把 `status>=400` 一律翻译成「伴侣服务不可用」，
用 4xx 会让用户看到完全错误的诊断。

元测试：把 server.py 里 `_SCAN_LOCK.acquire(blocking=False)` 换成 `acquire(True)`
或直接去掉锁，第 2~4 条必须判红。
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SERVICE = os.path.dirname(HERE)
if SERVICE not in sys.path:
    sys.path.insert(0, SERVICE)

import server  # noqa: E402

TEARDOWN = 1.5          # 假扫描耗时
pass_n = 0
fail_n = 0
FAILS = []


def check(name, cond, extra=""):
    global pass_n, fail_n
    if cond:
        pass_n += 1
    else:
        fail_n += 1
        FAILS.append("%s%s" % (name, (" — " + str(extra)) if extra != "" else ""))


class QuietHandler(server.Handler):
    def log_message(self, fmt, *args):   # 测试不需要访问日志
        pass


def post_scan(port, query="name=all", timeout=15):
    """发一次 POST /api/scan，返回 (http_code, body_dict, 耗时秒)。"""
    req = urllib.request.Request(
        "http://127.0.0.1:%d/api/scan?%s" % (port, query), data=b"", method="POST"
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = resp.getcode()
            body = json.loads(resp.read().decode("utf-8"))
        return code, body, time.time() - t0
    except urllib.error.HTTPError as e:                 # 4xx/5xx 也会走到这里
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:
            body = {}
        return e.code, body, time.time() - t0
    except Exception as e:                              # 超时/连接失败
        return 0, {"__error": str(e)}, time.time() - t0


def main():
    real_do_scan = server.do_scan
    calls = []

    def fake_do_scan(name="all", relaxed=False):
        calls.append((name, time.time()))
        time.sleep(TEARDOWN)
        return {"time": "2026-11-24T00:00:00", "mode": name, "strategies": [], "total": 0,
                "fake": True, "calls": len(calls)}

    server.do_scan = fake_do_scan
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    try:
        # ── 1. 单次请求：正常跑完，不是 busy ──
        code, body, cost = post_scan(port, "name=all")
        check("单次请求 HTTP 200", code == 200, code)
        check("单次请求真的执行了扫描（fake=True）", body.get("fake") is True, body)
        check("单次请求不返回 busy", not body.get("busy"), body.get("busy"))
        check("单次请求耗时接近假扫描耗时", cost >= TEARDOWN * 0.8, "%.2fs" % cost)

        # ── 2. 并发第二发：必须立刻被拒，且不能起第二份计算 ──
        calls.clear()
        first = {}

        def run_first():
            first["r"] = post_scan(port, "name=all")

        t = threading.Thread(target=run_first)
        t.start()
        time.sleep(0.30)                    # 让第一发先进到 sleep(TEARDOWN) 里
        check("第一发已开始计算", len(calls) == 1, calls)

        code2, body2, cost2 = post_scan(port, "name=all")
        check("并发请求 HTTP 仍是 200（不是 4xx，避免反代误报服务不可用）", code2 == 200, code2)
        check("并发请求 busy=true", body2.get("busy") is True, body2)
        check("并发请求 ok=false", body2.get("ok") is False, body2)
        check("并发请求带 elapsedSec", isinstance(body2.get("elapsedSec"), int), body2.get("elapsedSec"))
        check("并发请求**没有**起第二份计算", len(calls) == 1, calls)
        check("并发请求立刻返回（<0.6s，没有排队等第一发）", cost2 < 0.6, "%.2fs" % cost2)
        check("并发请求文案含「已」与「未重复」", "未重复" in str(body2.get("message")), body2.get("message"))

        t.join(timeout=TEARDOWN + 5)
        check("第一发正常完成（fake=True）", (first.get("r") or [None, {}])[1].get("fake") is True,
              (first.get("r") or [None, {}])[1])

        # ── 3. 第一发结束后，锁必须释放：再发一次应当真跑 ──
        calls.clear()
        code3, body3, cost3 = post_scan(port, "name=all")
        check("锁已释放：第三发真实执行", body3.get("fake") is True, body3)
        check("锁已释放：第三发不是 busy", not body3.get("busy"), body3)
        check("锁已释放：第三发确实调用了一次", len(calls) == 1, calls)
        check("锁已释放：耗时为完整假扫描", cost3 >= TEARDOWN * 0.8, "%.2fs" % cost3)

        # ── 4. 单策略扫描同样受保护（前端每行也有扫描按钮）──
        calls.clear()
        box = {}
        t2 = threading.Thread(target=lambda: box.update({"r": post_scan(port, "name=ma_volume")}))
        t2.start()
        time.sleep(0.30)
        c4, b4, cost4 = post_scan(port, "name=rps_breakout")
        check("不同策略名也共用同一把锁（全局单飞）", b4.get("busy") is True, b4)
        check("不同策略名被拒时没有起计算", len(calls) == 1, calls)
        check("被拒时告知正在跑的是哪个", b4.get("runningName") in ("ma_volume", "all"),
              b4.get("runningName"))
        t2.join(timeout=TEARDOWN + 5)
    finally:
        httpd.shutdown()
        httpd.server_close()
        server.do_scan = real_do_scan

    print("\nscan-singleflight: %d pass / %d fail" % (pass_n, fail_n))
    if fail_n:
        print("FAILS:")
        for f in FAILS:
            print("  - " + f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
