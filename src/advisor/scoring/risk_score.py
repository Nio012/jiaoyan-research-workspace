from __future__ import annotations


def risk_score(technical: dict, valuation_pe: float | None = None) -> float:
    score = 15 * len(technical.get("risk_flags", []))
    if valuation_pe and valuation_pe > 60:
        score += 20
    if technical.get("return_20d", 0) > 0.25:
        score += 20
    return min(100.0, float(score))
