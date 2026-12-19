import os
from datetime import date, timedelta

import pandas as pd

from advisor.data.validators import validate_ohlcv


class TushareConnector:
    def __init__(self):
        token = os.getenv("TUSHARE_TOKEN")
        if not token:
            raise RuntimeError("未配置 TUSHARE_TOKEN")
        import tushare as ts
        self.pro = ts.pro_api(token)

    def daily(self, code: str, end: date) -> pd.DataFrame:
        raw = self.pro.daily(ts_code=code, start_date=(end - timedelta(days=550)).strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))
        raw = raw.rename(columns={"trade_date": "date", "vol": "volume"})
        raw["date"] = pd.to_datetime(raw["date"])
        return validate_ohlcv(raw, "tushare")

