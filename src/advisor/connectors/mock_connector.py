from __future__ import annotations

import hashlib
from datetime import date

import numpy as np
import pandas as pd

INDEXES = {"上证指数": "000001.SH", "沪深300": "000300.SH", "中证500": "000905.SH", "中证1000": "000852.SH", "创业板指": "399006.SZ", "科创50": "000688.SH"}
OVERSEAS = ["^GSPC", "^IXIC", "^NDX", "^DJI", "SOXX", "SMH", "QQQ", "XLK", "TSLA", "TAN", "LIT", "ICLN", "IBB", "XBI", "XLV", "GLD", "CPER", "USO", "XLE", "XLF", "KRE"]


def _seed(key: str) -> int:
    return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)


def mock_ohlcv(key: str, end: date, periods: int = 320) -> pd.DataFrame:
    rng = np.random.default_rng(_seed(key))
    dates = pd.bdate_range(end=end, periods=periods)
    drift = ((_seed(key) % 17) - 5) / 100000
    returns = rng.normal(drift + 0.00035, 0.014, periods)
    close = (50 + _seed(key) % 200) * np.exp(np.cumsum(returns))
    open_ = close * (1 + rng.normal(0, 0.004, periods))
    high = np.maximum(open_, close) * (1 + rng.uniform(0.001, 0.018, periods))
    low = np.minimum(open_, close) * (1 - rng.uniform(0.001, 0.018, periods))
    volume = rng.lognormal(16, 0.35, periods)
    return pd.DataFrame({"date": dates, "open": open_, "high": high, "low": low, "close": close, "volume": volume, "amount": close * volume})


def mock_fundamentals(code: str) -> dict:
    rng = np.random.default_rng(_seed(code))
    return {"revenue_growth": round(float(rng.uniform(-5, 35)), 2), "profit_growth": round(float(rng.uniform(-15, 50)), 2), "roe": round(float(rng.uniform(5, 28)), 2), "gross_margin": round(float(rng.uniform(15, 65)), 2), "debt_ratio": round(float(rng.uniform(15, 70)), 2), "operating_cashflow_quality": round(float(rng.uniform(0.5, 1.8)), 2), "pe": round(float(rng.uniform(8, 65)), 2), "pb": round(float(rng.uniform(0.8, 8)), 2)}

