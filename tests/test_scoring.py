from advisor.scoring.industry_rotation_score import industry_total


def test_industry_formula_and_bounds():
    weights = {"trend": .25, "relative_strength": .2, "moneyflow": .15, "fundamental": .15, "catalyst": .15, "risk": .1}
    values = {"trend": 80, "relative_strength": 70, "moneyflow": 60, "fundamental": 50, "catalyst": 40, "risk": 20}
    score = industry_total("半导体", values, weights)
    assert score.total_score == 54.5
    assert score.conclusion == "观察"

