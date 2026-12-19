import pandas as pd


def add_trend(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    for window in (20, 60, 120, 250):
        out[f"ma{window}"] = out["close"].rolling(window).mean()
    out["ma60_slope"] = out["ma60"].diff(5) / 5
    out["high_60"] = out["close"].rolling(60).max()
    out["high_120"] = out["close"].rolling(120).max()
    return out

