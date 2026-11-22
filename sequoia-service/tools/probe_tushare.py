#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Tushare 独立对账探针（第二数据源）。

存在理由：库里有 204 只 688 科创板票的 volume/turnover 疑似被复权因子同源放大约 100 倍。
判定依据目前只有「内部自洽」（turnover/(volume*close)≈1），**没有任何独立源能证伪**——
内部自洽只能说明两个字段一起错，不能说明它们是对的。

本脚本用 Tushare（独立第二源）拉同一只票同一天的原始数据，并排打印，让人自己判断。
**刻意不自动下结论、不自动换算单位**：单位搞错本身就可能是数据事故的原因之一，
自动换算会把「两个错误恰好抵消」伪装成「对上了」。

用法：
    python tools/probe_tushare.py --check              # 只检查环境（是否装了库、有没有 token）
    python tools/probe_tushare.py --probe 688003       # 拉这只票最近 5 天，与本地库并排比
    python tools/probe_tushare.py --probe 600009 --days 10

准备：
    pip install tushare pandas
    注册 https://tushare.pro 拿 token，然后
      Windows:  set TUSHARE_TOKEN=你的token      （当前会话）
                setx TUSHARE_TOKEN 你的token      （永久，需重开终端）
      Linux/macOS: export TUSHARE_TOKEN=你的token

单位对照（Tushare 官方口径，供判断时参考，脚本不做换算）：
    pro.daily()  vol    → 手（1 手 = 100 股）
    pro.daily()  amount → 千元
    本项目 stock_daily.volume  → 股
    本项目 stock_daily.turnover → 元
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_DB = os.path.join(ROOT, "data", "sequoia_v2.db")


def check_env() -> int:
    """检查 tushare 是否可用。返回 0=可用，2=不可用。"""
    ok = True

    try:
        import tushare  # noqa: F401
        print("[OK]   tushare 已安装（%s）" % tushare.__version__)
    except Exception as e:
        ok = False
        print("[缺失] tushare 未安装：%s" % e)
        print("       安装：pip install tushare pandas")

    tok = os.environ.get("TUSHARE_TOKEN") or os.environ.get("TUSHARE_API_TOKEN")
    if tok:
        print("[OK]   TUSHARE_TOKEN 已设置（%s***%s）" % (tok[:6], tok[-3:]))
    else:
        ok = False
        print("[缺失] TUSHARE_TOKEN 未设置")
        print("       注册 https://tushare.pro → 个人主页拿 token")
        print("       Windows: setx TUSHARE_TOKEN 你的token   （设置后需重开终端）")

    try:
        import pandas  # noqa: F401
        print("[OK]   pandas 已安装（%s）" % pandas.__version__)
    except Exception:
        print("[警告] pandas 未安装（tushare 依赖它）")

    if not ok:
        print("\n环境不完整，无法真跑。骨架已就绪，补齐上面缺的即可。")
        return 2
    print("\n环境就绪。")
    return 0


def _ts_code(symbol: str) -> str:
    """6 位代码 → Tushare 的 ts_code。"""
    s = symbol.strip()
    if "." in s:
        return s
    if s.startswith(("6", "9")):
        return s + ".SH"
    if s.startswith(("0", "3")):
        return s + ".SZ"
    if s.startswith(("4", "8")):
        return s + ".BJ"
    return s + ".SH"


def probe(symbol: str, days: int, db: str) -> int:
    """并排打印本地库与 Tushare 的原始值，不做任何单位换算。"""
    try:
        import tushare as ts
    except Exception as e:
        print("tushare 不可用：%s" % e, file=sys.stderr)
        return 2

    tok = os.environ.get("TUSHARE_TOKEN") or os.environ.get("TUSHARE_API_TOKEN")
    if not tok:
        print("缺 TUSHARE_TOKEN，先跑 --check 看怎么配。", file=sys.stderr)
        return 2

    code = _ts_code(symbol)
    sym6 = code.split(".")[0]

    # 1) 本地库最近 N 天
    conn = sqlite3.connect(db)
    local = conn.execute(
        "SELECT date, open, close, volume, turnover FROM stock_daily "
        "WHERE symbol=? ORDER BY date DESC LIMIT ?", (sym6, days)
    ).fetchall()
    conn.close()
    if not local:
        print("本地库里没有 %s 的数据" % sym6, file=sys.stderr)
        return 2

    start = local[-1][0].replace("-", "")
    end = local[0][0].replace("-", "")

    # 2) Tushare 同期
    pro = ts.pro_api(tok)
    try:
        df = pro.daily(ts_code=code, start_date=start, end_date=end)
    except Exception as e:
        print("Tushare 调用失败：%s" % e, file=sys.stderr)
        print("常见原因：token 无效 / 积分不足 / 频率超限", file=sys.stderr)
        return 2
    if df is None or df.empty:
        print("Tushare 返回空（该票可能停牌或代码不对）", file=sys.stderr)
        return 1

    tsmap = {str(r["trade_date"]): r for _, r in df.iterrows()}

    print("=" * 96)
    print("代码 %s   对比区间 %s ~ %s   （原始值，未做任何单位换算）" % (code, start, end))
    print("=" * 96)
    hdr = ("日期        本地volume    Tushare.vol   倍数  |  本地turnover      Tushare.amount   倍数")
    print(hdr)
    print("-" * 96)

    ratios_v, ratios_t = [], []
    for d, o, c, v, t in local:
        key = d.replace("-", "")
        row = tsmap.get(key)
        if row is None:
            print("%s  %14.0f  %14s  %6s  |  %16.0f  %16s  %6s"
                  % (d, v, "—", "—", t, "—", "—"))
            continue
        tv = float(row["vol"]) if row["vol"] is not None else None
        ta = float(row["amount"]) if row["amount"] is not None else None
        # 倍数是「本地 / Tushare 原始值」，不换算单位；用来观察是否有稳定数量级差
        rv = (v / tv) if tv else None
        rt = (t / ta) if ta else None
        if rv:
            ratios_v.append(rv)
        if rt:
            ratios_t.append(rt)
        print("%s  %14.0f  %14.0f  %6.1f  |  %16.0f  %16.0f  %6.1f"
              % (d, v, tv, rv or 0, t, ta, rt or 0))

    print("-" * 96)
    print("说明：Tushare 的 vol 单位是「手」(1 手=100 股)，amount 单位是「千元」；")
    print("      本库 volume 单位为「股」，turnover 单位为「元」。")
    print("      所以「倍数」若稳定在 100 附近，恰好说明两库单位差 100 倍，数据本身一致；")
    print("      若倍数不在 100 附近而是别的稳定值，那才是真的数值不一致。")

    if ratios_v:
        import statistics as st
        mv, sv = st.mean(ratios_v), (st.pstdev(ratios_v) if len(ratios_v) > 1 else 0.0)
        print("\nvolume 倍数：均值 %.2f，标准差 %.4f（越小越说明是稳定换算关系而非随机误差）"
              % (mv, sv))
    if ratios_t:
        import statistics as st
        mt, stt = st.mean(ratios_t), (st.pstdev(ratios_t) if len(ratios_t) > 1 else 0.0)
        print("turnover 倍数：均值 %.2f，标准差 %.4f" % (mt, stt))

    print("\n判读提示（不自动下结论，自己看）：")
    print("  · 若 volume 倍数≈100 且 turnover 倍数≈1000 → 两库一致，只是单位不同，我们的数据没错")
    print("  · 若倍数≈10000 或≈1 → 数量级异常，需要进一步查是哪边错了")
    print("  · 688 票若在 Tushare 上量级远小于本地 → 坐实「被放大」这件事")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Tushare 独立第二源对账探针")
    ap.add_argument("--check", action="store_true", help="只检查环境")
    ap.add_argument("--probe", default="", help="要对比的股票代码，如 688003 或 600009")
    ap.add_argument("--days", type=int, default=5, help="对比最近几天（默认 5）")
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args(argv)

    if args.check:
        return check_env()
    if args.probe:
        return probe(args.probe, args.days, args.db)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
