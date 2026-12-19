def leader_scores(fundamentals: dict, technical: dict) -> dict[str, float]:
    f = 50 + fundamentals.get("roe", 0) + fundamentals.get("profit_growth", 0) * 0.4 - max(fundamentals.get("debt_ratio", 50) - 55, 0) * 0.5
    t = 50 + technical.get("score", 0) * 6
    e = 50 + fundamentals.get("profit_growth", 0) * 0.6 + technical.get("return_20d", 0) * 80
    return {"fundamental": round(max(0, min(100, f)), 2), "trend": round(max(0, min(100, t)), 2), "elastic": round(max(0, min(100, e)), 2)}

