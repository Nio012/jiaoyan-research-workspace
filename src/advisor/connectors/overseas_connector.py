from datetime import date, timedelta

import pandas as pd

from advisor.data.validators import validate_ohlcv


class OverseasConnector:
    def history(self, tickers: list[str], end: date) -> dict[str, pd.DataFrame]:
        import yfinance as yf
        raw = yf.download(tickers, start=end - timedelta(days=500), end=end + timedelta(days=1), auto_adjust=True, group_by="ticker", progress=False, threads=True)
        result = {}
        for ticker in tickers:
            frame = raw[ticker].reset_index() if len(tickers) > 1 else raw.reset_index()
            frame.columns = [str(c).lower() for c in frame.columns]
            result[ticker] = validate_ohlcv(frame, f"yfinance:{ticker}")
        return result

