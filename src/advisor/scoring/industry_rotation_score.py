from __future__ import annotations

from advisor.data.schema import IndustryScore


def industry_total(industry: str, components: dict[str, float], weights: dict[str, float]) -> IndustryScore:
    total = (
        weights["trend"] * components["trend"]
        + weights["relative_strength"] * components["relative_strength"]
        + weights["moneyflow"] * components["moneyflow"]
        + weights["fundamental"] * components["fundamental"]
        + weights["catalyst"] * components["catalyst"]
        - weights["risk"] * components["risk"]
    )
    total = max(0.0, min(100.0, total))
    conclusion = "超配" if total >= 65 else "观察" if total >= 50 else "低配" if total >= 35 else "风险"
    return IndustryScore(industry=industry, total_score=round(total, 2), trend_score=round(components["trend"], 2), relative_strength_score=round(components["relative_strength"], 2), moneyflow_score=round(components["moneyflow"], 2), fundamental_score=round(components["fundamental"], 2), catalyst_score=round(components["catalyst"], 2), risk_score=round(components["risk"], 2), conclusion=conclusion)

