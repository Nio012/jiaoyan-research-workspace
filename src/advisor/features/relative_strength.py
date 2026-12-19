import pandas as pd


def relative_returns(asset: pd.DataFrame, benchmark: pd.DataFrame) -> dict[str, float]:
    def ret(frame: pd.DataFrame, days: int) -> float:
        return float(frame["close"].iloc[-1] / frame["close"].iloc[-days - 1] - 1) if len(frame) > days else 0.0
    return {f"rs_{days}d": ret(asset, days) - ret(benchmark, days) for days in (20, 60, 120)}

