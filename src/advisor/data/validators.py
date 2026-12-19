import pandas as pd

OHLCV_COLUMNS = ("date", "open", "high", "low", "close", "volume")


def validate_ohlcv(frame: pd.DataFrame, source: str = "unknown") -> pd.DataFrame:
    missing = set(OHLCV_COLUMNS) - set(frame.columns)
    if missing:
        raise ValueError(f"{source} OHLCV 缺少字段: {sorted(missing)}")
    out = frame.copy()
    out["date"] = pd.to_datetime(out["date"], errors="raise")
    for col in OHLCV_COLUMNS[1:]:
        out[col] = pd.to_numeric(out[col], errors="raise")
    if out.empty or (out[["open", "high", "low", "close"]] <= 0).any().any():
        raise ValueError(f"{source} OHLCV 为空或包含非正价格")
    return out.sort_values("date").drop_duplicates("date").reset_index(drop=True)

