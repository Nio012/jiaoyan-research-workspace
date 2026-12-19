from __future__ import annotations

import math

import pandas as pd

from advisor.features.momentum import add_momentum
from advisor.features.trend import add_trend
from advisor.features.volume_moneyflow import add_volume_features
from advisor.features.volatility import atr


def _ret(frame: pd.DataFrame, days: int) -> float:
    return float(frame["close"].iloc[-1] / frame["close"].iloc[-days - 1] - 1) if len(frame) > days else 0.0


def technical_rating(ohlcv: pd.DataFrame, benchmark: pd.DataFrame | None = None, industry: pd.DataFrame | None = None) -> dict:
    if len(ohlcv) < 130:
        raise ValueError("技术评级至少需要 130 个交易日")
    x = add_volume_features(add_momentum(add_trend(ohlcv)))
    x["atr14"] = atr(x)
    row, prev = x.iloc[-1], x.iloc[-2]
    score, risks, reasons = 0, [], []
    for window in (20, 60, 120):
        above = row["close"] > row[f"ma{window}"]
        score += 1 if above else -1
        reasons.append(f"收盘价{'站上' if above else '跌破'}MA{window}")
    score += int(row["ma20"] > row["ma60"])
    score += int(row["ma60_slope"] > 0)
    if 50 <= row["rsi14"] <= 70:
        score += 1
    if row["rsi14"] > 75:
        risks.append("RSI>75，短期过热")
    if row["macd"] > row["macd_signal"] and prev["macd"] <= prev["macd_signal"]:
        score += 1
    if row["macd_hist"] > prev["macd_hist"] > 0:
        score += 1
    score += int(_ret(x, 20) > 0) + int(_ret(x, 60) > 0)
    if industry is not None:
        score += int(_ret(x, 20) > _ret(industry, 20))
        score += int(_ret(x, 60) > _ret(industry, 60))
        if benchmark is not None:
            score += int(_ret(industry, 60) > _ret(benchmark, 60))
    price_up = row["close"] > prev["close"]
    if row["volume"] > row["volume_ma20"] and price_up:
        score += 1
    upper_shadow = row["high"] - max(row["open"], row["close"])
    body = abs(row["close"] - row["open"])
    if row["volume"] > row["volume_ma20"] * 1.8 and upper_shadow > max(body * 1.5, 1e-9):
        risks.append("放量长上影")
    if not price_up and row["volume"] < row["volume_ma20"]:
        score += 1
    if row["close"] < row["ma20"]:
        risks.append("跌破MA20")
    rating = "强趋势" if score >= 7 else "趋势偏强" if score >= 4 else "中性偏强" if score >= 1 else "中性偏弱" if score >= -2 else "趋势破坏"
    return {"score": int(score), "rating": rating, "risk_flags": risks, "reasons": reasons, "rsi": round(float(row["rsi14"]), 2), "macd": round(float(row["macd"]), 4), "atr": round(float(row["atr14"]), 4), "support_ma20": round(float(row["ma20"]), 2), "support_ma60": round(float(row["ma60"]), 2), "pressure_120d": round(float(x["high"].tail(120).max()), 2), "return_20d": round(_ret(x, 20), 4), "return_60d": round(_ret(x, 60), 4)}

