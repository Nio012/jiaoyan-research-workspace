from advisor.data.schema import MarketRegime


def market_regime(index_ratings: list[dict]) -> MarketRegime:
    if not index_ratings:
        return MarketRegime(status="Neutral", suggested_equity_exposure="40%-70%", reasoning=["指数数据缺失，采用中性降级判断"], risk_points=["数据不足"])
    scores = [x["technical"]["score"] for x in index_ratings]
    mean = sum(scores) / len(scores)
    breadth = sum(s >= 4 for s in scores) / len(scores)
    if mean >= 5 and breadth >= 0.6:
        status, exposure = "Risk-on", "70%-90%"
    elif mean >= 1:
        status, exposure = "Neutral", "40%-70%"
    elif mean >= -2:
        status, exposure = "Risk-off", "20%-40%"
    else:
        status, exposure = "High-risk", "0%-20%"
    return MarketRegime(status=status, suggested_equity_exposure=exposure, reasoning=[f"六大指数技术均分 {mean:.1f}", f"偏强指数占比 {breadth:.0%}"], risk_points=[] if mean >= 1 else ["指数趋势与市场宽度偏弱"])

