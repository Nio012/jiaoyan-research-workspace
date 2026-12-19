from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from advisor.data.validators import validate_ohlcv


class AKShareConnector:
    def _ak(self):
        import akshare as ak
        return ak

    def stock_daily(self, code: str, end: date) -> pd.DataFrame:
        symbol = code.split(".")[0]
        raw = self._ak().stock_zh_a_hist(symbol=symbol, period="daily", start_date=(end - timedelta(days=550)).strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), adjust="qfq")
        raw = raw.rename(columns={"日期": "date", "开盘": "open", "最高": "high", "最低": "low", "收盘": "close", "成交量": "volume", "成交额": "amount"})
        return validate_ohlcv(raw, "akshare")

    def industry_daily(self, name: str, end: date) -> pd.DataFrame:
        raw = self._ak().stock_board_industry_hist_em(symbol=name, start_date=(end - timedelta(days=550)).strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), period="日k", adjust="qfq")
        raw = raw.rename(columns={"日期": "date", "开盘": "open", "最高": "high", "最低": "low", "收盘": "close", "成交量": "volume", "成交额": "amount"})
        return validate_ohlcv(raw, "akshare-industry")

