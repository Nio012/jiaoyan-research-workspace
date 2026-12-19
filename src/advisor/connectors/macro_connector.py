from datetime import date


class MacroConnector:
    """Official macro connector boundary. MVP accepts cached/manual observations."""

    def snapshot(self, as_of: date) -> dict:
        return {"as_of": as_of.isoformat(), "macro_regime": "中性", "policy_bias": "积极", "liquidity": "合理充裕", "favored_sectors": ["高端制造", "科技成长", "高股息"], "risk_points": ["宏观数据发布存在时滞"]}

