"""定增公告监控策略：推送最近发布的定向增发公告。"""

from datetime import date, timedelta

import pandas as pd

from sequoia_x.core.logger import get_logger
from sequoia_x.strategy.base import BaseStrategy

logger = get_logger(__name__)


class PrivatePlacementStrategy(BaseStrategy):
    """定增公告监控策略。

    数据源：akshare stock_qbzf_em()（东方财富-全部增发）
    逻辑：筛选最近 7 天内发行日期的定向增发公告，推送至飞书。

    失败语义（与项目红线「单源不伪装、错要可见」一致）
    --------------------------------------------------
    这个策略只有 akshare 一个数据源，没有兜底。所以三种情况必须**分开**：

      * `import akshare` 失败 → 抛 `RuntimeError`（**功能不可用**）；
      * `ak.stock_qbzf_em()` 失败 → 抛 `RuntimeError`（**数据源失败**）；
      * 请求成功但没有符合条件的公告 → `logger.info` + 返回 `[]`（**今天确实没有**）。

    前两种以前被 `except Exception: return []` 吞掉，`server.do_scan()` 拿到的 item
    是 `count=0` 且**没有 error 字段**，前端显示"定增套利 0 只"——用户会读成"今天没有
    定增机会"，实际是功能根本不可用。那是静默错数，不是容错。

    Attributes:
        webhook_key: 路由到 'private_placement' 飞书机器人。
    """

    webhook_key: str = "private_placement"
    _LOOKBACK_DAYS: int = 7  # 回看天数，覆盖一周内的新公告

    def run(self) -> list[str]:
        """拉取定增公告，返回近期有定向增发的股票代码列表。

        Raises:
            RuntimeError: 未安装 akshare，或数据源调用失败。
        """
        try:
            import akshare as ak
        except ImportError as exc:
            # 依赖缺失与"今天没有定增"是两件事：前者功能不可用，必须冒到接口层。
            raise RuntimeError(
                "依赖缺失：未安装 akshare，定增公告无法获取（pip install akshare）"
            ) from exc

        try:
            df = ak.stock_qbzf_em()
        except Exception as exc:
            raise RuntimeError("定增数据源失败：%s" % exc) from exc

        if df is None or df.empty:
            # 请求成功、结果为 0 条 —— 这是正常的"今天没有"，不报错。
            logger.info("PrivatePlacementStrategy 无定增数据")
            return []

        # 只保留定向增发（排除公开增发）
        df = df[df["发行方式"] == "定向增发"]

        if df.empty:
            return []

        # 按发行日期过滤：只保留最近 N 天内的公告
        today = date.today()
        cutoff = today - timedelta(days=self._LOOKBACK_DAYS)

        df["发行日期"] = pd.to_datetime(df["发行日期"], errors="coerce")
        df = df.dropna(subset=["发行日期"])
        df = df[df["发行日期"].dt.date >= cutoff]

        if df.empty:
            logger.info("PrivatePlacementStrategy 近期无新定增公告")
            return []

        # 按发行日期降序（最新的在前）
        df = df.sort_values("发行日期", ascending=False)

        # 提取股票代码（去掉可能的前缀，保留纯数字）
        symbols = df["股票代码"].astype(str).str.extract(r"(\d{6})")[0].dropna().tolist()

        # 去重（同一只票可能有多次定增）
        seen = set()
        unique_symbols = []
        for s in symbols:
            if s not in seen:
                seen.add(s)
                unique_symbols.append(s)

        logger.info(f"PrivatePlacementStrategy 选出 {len(unique_symbols)} 只股票")
        return unique_symbols
