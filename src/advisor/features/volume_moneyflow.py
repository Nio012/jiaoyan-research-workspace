import pandas as pd


def add_volume_features(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.copy()
    amount = out["amount"] if "amount" in out else out["close"] * out["volume"]
    out["amount"] = amount
    out["amount_ma20"] = amount.rolling(20).mean()
    out["amount_ma60"] = amount.rolling(60).mean()
    out["volume_ma20"] = out["volume"].rolling(20).mean()
    return out

