import pandas as pd
import sqlite3
from sequoia_x.strategy.base import BaseStrategy
from sequoia_x.core.logger import get_logger

logger = get_logger(__name__)

# 写生产声明（供 sequoia-service/tests/isolation_scan.py 默认拒绝校验）。
__WRITE_PROD__ = (
    ("run", "self.engine.db_path",
     "只读路径：本条 SELECT symbol/date/close/high，全函数无任何 INSERT/UPDATE，"
     "写能力纯属 sqlite3.connect 的静态误报；库路径由注入的 DataEngine 提供、无 --db 形参，"
     "属只读路径，不可隔离也不需要隔离"),
)


class RpsBreakoutStrategy(BaseStrategy):
    """RPS 极强动量突破策略"""

    webhook_key: str = "rps"
    rps_period: int = 120
    rps_threshold: int = 90

    def run(self) -> list[str]:
        """按 RPS 极强动量 + 突破选出股票。

        Raises:
            RuntimeError: 读库失败。**读不到数据 ≠ 今天没有信号** —— 以前这里
                `except Exception: return []`，`server.do_scan()` 拿到的 item 是
                `count=0` 且没有 error 字段，页面显示"欧奈尔RPS突破 0 只"，
                用户读成"今天没机会"，实际是数据根本读不出来（静默错数）。
        """
        try:
            with sqlite3.connect(self.engine.db_path) as conn:
                df = pd.read_sql("SELECT symbol, date, close, high FROM stock_daily", conn)
        except Exception as exc:
            # 先留日志（排障要看原始异常），再抛出去让 do_scan 记成 error 字段。
            logger.error(f"读取数据库失败: {exc}")
            raise RuntimeError("读取数据库失败：%s" % exc) from exc

        if df.empty:
            # 请求成功、表里就是没数据 —— 与"读失败"是两件事，不报错。
            return []

        df['date'] = pd.to_datetime(df['date'])
        df = df.sort_values(['symbol', 'date'])

        # 纵向计算涨幅
        df['close_shift'] = df.groupby('symbol')['close'].shift(self.rps_period)
        df['pct_change'] = (df['close'] - df['close_shift']) / df['close_shift']

        latest_date = df['date'].max()
        latest_df = df[df['date'] == latest_date].copy()
        latest_df = latest_df.dropna(subset=['pct_change'])

        # 横向排位 (RPS)
        latest_df['rps'] = latest_df['pct_change'].rank(pct=True) * 100
        strong_stocks = latest_df[latest_df['rps'] >= self.rps_threshold].copy()

        # 计算滚动最高价
        roll_high = df.groupby('symbol')['high'].rolling(
            window=self.rps_period, min_periods=self.rps_period // 2
        ).max().reset_index(level=0, drop=True)
        df['roll_high'] = roll_high

        latest_roll_high = df[df['date'] == latest_date][['symbol', 'roll_high']]
        strong_stocks = strong_stocks.merge(latest_roll_high, on='symbol')

        # 突破判定
        breakout_condition = strong_stocks['close'] >= strong_stocks['roll_high'] * 0.90
        selected = strong_stocks[breakout_condition]

        logger.info(f"RpsBreakoutStrategy 选出 {len(selected)} 只股票")
        return selected['symbol'].tolist()