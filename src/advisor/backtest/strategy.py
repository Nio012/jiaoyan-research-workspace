from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

from advisor.backtest.data_feed import PanelData


def _compare(lhs: float | None, op: str, rhs: float) -> bool:
    if lhs is None:
        return False
    if op == ">":
        return lhs > rhs
    if op == ">=":
        return lhs >= rhs
    if op == "<":
        return lhs < rhs
    if op == "<=":
        return lhs <= rhs
    if op == "==":
        return lhs == rhs
    if op == "!=":
        return lhs != rhs
    return False


@dataclass
class StrategySpec:
    """通用声明式策略规范：支持任意标的池、市场择时门禁、多因子过滤、多因子加权排序、再平衡与风控配置。"""

    name: str
    strategy_type: str = "rule"  # "rule" | "fixed_weights" | registered custom plugin name
    description: str = ""
    universe: str = "sector_etf"  # "sector_etf" | "broad_etf" | "all_etf" | "custom"
    custom_codes: list[str] = field(default_factory=list)
    rebalance_days: int = 20  # 调仓频率（交易日，如 5/20/60/120）
    top_n: int = 3
    max_single_weight: float = 0.40
    # 排序打分因子：[{factor: "flow_60d_pct", weight: 0.6, ascending: False}, ...]
    rank_factors: list[dict[str, Any]] = field(default_factory=list)
    # 个股/ETF 过滤规则（全部满足才入选）：[{factor: "ret_60d", op: ">", value: 0}, ...]
    asset_filters: list[dict[str, Any]] = field(default_factory=list)
    # 市场级择时门禁（如不满足则切入 defensive_asset / 降仓至 defensive_ratio）
    # [{factor: "sector_flow_20d_yi", op: ">", value: 0}]
    market_gates: list[dict[str, Any]] = field(default_factory=list)
    market_gate_logic: str = "all"  # "all" (AND) | "any" (OR)
    defensive_asset: str = ""  # 如 "511090" (30年国债ETF) 或 "" (纯现金)
    defensive_weight: float = 0.50  # 门禁未通过时，保留多少仓位在风险资产（0.0=全切防御，0.5=半仓防御）
    # 固定配比策略权重：{code: weight}（总和 <= 1.0，剩余自动现金）
    fixed_weights: dict[str, float] = field(default_factory=dict)
    # 费用与滑点
    fee_bps: float = 5.0  # 单边手续费+滑点（bps，5 bps = 0.05%）

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StrategySpec":
        return cls(
            name=str(data.get("name") or "未命名策略").strip(),
            strategy_type=str(data.get("strategy_type") or "rule").strip(),
            description=str(data.get("description") or "").strip(),
            universe=str(data.get("universe") or "sector_etf").strip(),
            custom_codes=[str(c).strip() for c in (data.get("custom_codes") or []) if str(c).strip()],
            rebalance_days=max(1, int(data.get("rebalance_days") or 20)),
            top_n=max(1, int(data.get("top_n") or 3)),
            max_single_weight=max(0.05, min(1.0, float(data.get("max_single_weight") or 0.40))),
            rank_factors=list(data.get("rank_factors") or []),
            asset_filters=list(data.get("asset_filters") or []),
            market_gates=list(data.get("market_gates") or []),
            market_gate_logic=str(data.get("market_gate_logic") or "all").lower(),
            defensive_asset=str(data.get("defensive_asset") or "").strip(),
            defensive_weight=max(0.0, min(1.0, float(data.get("defensive_weight", 0.0)))),
            fixed_weights={str(k).strip(): float(v) for k, v in (data.get("fixed_weights") or {}).items() if float(v) > 0},
            fee_bps=max(0.0, float(data.get("fee_bps", 5.0))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "strategy_type": self.strategy_type,
            "description": self.description,
            "universe": self.universe,
            "custom_codes": list(self.custom_codes),
            "rebalance_days": self.rebalance_days,
            "top_n": self.top_n,
            "max_single_weight": self.max_single_weight,
            "rank_factors": list(self.rank_factors),
            "asset_filters": list(self.asset_filters),
            "market_gates": list(self.market_gates),
            "market_gate_logic": self.market_gate_logic,
            "defensive_asset": self.defensive_asset,
            "defensive_weight": self.defensive_weight,
            "fixed_weights": dict(self.fixed_weights),
            "fee_bps": self.fee_bps,
        }


class BaseStrategy(ABC):
    """通用策略插件基类：仅接收截至 idx 日（绝不含未来信息）的数据面板，返回目标持仓权重。"""

    def __init__(self, spec: StrategySpec) -> None:
        self.spec = spec

    @abstractmethod
    def target_weights(self, panel: PanelData, idx: int) -> tuple[dict[str, float], str]:
        """返回 (目标权重字典 {code: weight}, 调仓理由说明)。总权重 <= 1.0，剩余自动为现金。"""


class DeclarativeRuleStrategy(BaseStrategy):
    """通用声明式策略解释器：无需写代码，任意组合标的池 + 市场门禁 + 过滤规则 + 多因子排序。"""

    def _candidate_codes(self, panel: PanelData) -> list[str]:
        u = self.spec.universe
        if u == "custom" and self.spec.custom_codes:
            return [c for c in self.spec.custom_codes if c in panel.assets]
        if u == "sector_etf":
            return [c for c, m in panel.assets.items() if m.get("category") == "行业主题"]
        if u == "broad_etf":
            return [c for c, m in panel.assets.items() if m.get("category") == "宽基" and m.get("sub_category") != "债券/防御"]
        return [c for c, m in panel.assets.items() if m.get("sub_category") != "债券/防御"]

    def _check_market_gates(self, panel: PanelData, idx: int) -> tuple[bool, list[str]]:
        gates = self.spec.market_gates
        if not gates:
            return True, []
        results: list[bool] = []
        notes: list[str] = []
        for g in gates:
            fac = str(g.get("factor") or "")
            op = str(g.get("op") or ">")
            val = float(g.get("value", 0.0))
            cur = panel.market_factor(idx, fac)
            ok = _compare(cur, op, val)
            results.append(ok)
            notes.append(f"{fac}={cur if cur is not None else 'NA'}{op}{val}({'✓' if ok else '✗'})")
        passed = any(results) if self.spec.market_gate_logic == "any" else all(results)
        return passed, notes

    def target_weights(self, panel: PanelData, idx: int) -> tuple[dict[str, float], str]:
        # 1. 固定权重再平衡策略（支持任意自选股票/ETF 组合权重对比与定期再平衡）
        if self.spec.strategy_type == "fixed_weights" or self.spec.fixed_weights:
            valid = {c: w for c, w in self.spec.fixed_weights.items() if c in panel.close and panel.close[c][idx]}
            total_w = sum(valid.values())
            if total_w > 1.0:
                valid = {c: round(w / total_w, 6) for c, w in valid.items()}
            return valid, f"固定目标权重再平衡（股票/ETF 仓位 {sum(valid.values())*100:.1f}%，现金 {(1-sum(valid.values()))*100:.1f}%）"

        # 2. 检查市场级择时门禁
        gate_passed, gate_notes = self._check_market_gates(panel, idx)
        risk_budget = 1.0 if gate_passed else self.spec.defensive_weight
        defensive_budget = max(0.0, 1.0 - risk_budget)

        # 3. 候选池 + 个股/ETF 过滤条件
        candidates = self._candidate_codes(panel)
        passed_codes: list[str] = []
        for c in candidates:
            px = panel.close.get(c, [None])[idx]
            if px is None or px <= 0:
                continue
            ok_all = True
            for flt in self.spec.asset_filters:
                fac = str(flt.get("factor") or "")
                op = str(flt.get("op") or ">")
                val = float(flt.get("value", 0.0))
                if not _compare(panel.factor_value(c, idx, fac), op, val):
                    ok_all = False
                    break
            if ok_all:
                passed_codes.append(c)

        # 4. 多因子横截面排名打分（百分比秩加权，量纲天然统一）
        rank_factors = self.spec.rank_factors or [{"factor": "flow_60d_pct", "weight": 1.0, "ascending": False}]
        scores: dict[str, float] = {c: 0.0 for c in passed_codes}
        if passed_codes:
            for rf in rank_factors:
                fac = str(rf.get("factor") or "")
                w = float(rf.get("weight", 1.0))
                asc = bool(rf.get("ascending", False))
                vals = [(c, panel.factor_value(c, idx, fac)) for c in passed_codes]
                valid_vals = [(c, v) for c, v in vals if v is not None]
                if not valid_vals:
                    continue
                valid_vals.sort(key=lambda x: x[1], reverse=not asc)
                m = len(valid_vals)
                for rank_i, (c, _) in enumerate(valid_vals):
                    pct_score = (m - rank_i) / m  # 1.0 为最优
                    scores[c] += pct_score * w

        ranked = sorted(passed_codes, key=lambda c: scores[c], reverse=True)
        picked = ranked[: self.spec.top_n]

        weights: dict[str, float] = {}
        if picked and risk_budget > 0:
            raw_each = min(self.spec.max_single_weight, risk_budget / len(picked))
            for c in picked:
                weights[c] = round(raw_each, 6)

        allocated = sum(weights.values())
        rem = max(0.0, 1.0 - allocated)
        if rem > 1e-4 and self.spec.defensive_asset and self.spec.defensive_asset in panel.close and panel.close[self.spec.defensive_asset][idx]:
            # 未分配资金（含门禁触发时的防御预算或选不满 Top N 的空仓）切入防御资产（如 30 年国债 ETF）
            weights[self.spec.defensive_asset] = round(weights.get(self.spec.defensive_asset, 0.0) + rem, 6)

        gate_txt = (f"门禁({'通过' if gate_passed else '触发防御'}：" + " ".join(gate_notes) + ") · ") if gate_notes else ""
        picked_names = [panel.assets[c]["name"] for c in picked if c in panel.assets]
        note = f"{gate_txt}入选 {len(picked)}/{len(candidates)}：{'、'.join(picked_names) or '空仓防御'}"
        return weights, note


class StrategyRegistry:
    """可扩展策略插件注册表：内置通用声明式引擎，也允许任意 Python 策略类注册。"""

    _plugins: dict[str, Callable[[StrategySpec], BaseStrategy]] = {
        "rule": DeclarativeRuleStrategy,
        "fixed_weights": DeclarativeRuleStrategy,
    }

    @classmethod
    def register(cls, strategy_type: str, factory: Callable[[StrategySpec], BaseStrategy]) -> None:
        cls._plugins[str(strategy_type).strip()] = factory

    @classmethod
    def build(cls, spec: StrategySpec) -> BaseStrategy:
        factory = cls._plugins.get(spec.strategy_type, DeclarativeRuleStrategy)
        return factory(spec)


def build_strategy(spec: StrategySpec | dict[str, Any]) -> BaseStrategy:
    resolved = spec if isinstance(spec, StrategySpec) else StrategySpec.from_dict(spec)
    return StrategyRegistry.build(resolved)


# 开箱即用的 4 套声明式策略模板（全部运行在同一个通用引擎上，用户可在页面任意改参或新建）
BUILTIN_STRATEGY_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "tpl_etf_flow_60d",
        "name": "行业 ETF 60D 资金流 Top 3（60日轮动）",
        "strategy_type": "rule",
        "description": "每 60 个交易日从全部行业主题 ETF 中，筛选近 60 日净申赎为正且按净申赎率排名前 3 等权持有，匹配 60–120 日持股周期。",
        "universe": "sector_etf",
        "rebalance_days": 60,
        "top_n": 3,
        "max_single_weight": 0.35,
        "rank_factors": [{"factor": "flow_60d_pct", "weight": 1.0, "ascending": False}],
        "asset_filters": [{"factor": "flow_60d_yi", "op": ">", "value": 0}],
        "market_gates": [],
        "defensive_asset": "",
        "defensive_weight": 0.0,
        "fee_bps": 5.0,
    },
    {
        "id": "tpl_broad_sector_resonance",
        "name": "宽基托底 × 行业 ETF 共振择时（20日轮动）",
        "strategy_type": "rule",
        "description": "检验“国家队买宽基 + 行业 ETF 20D 转正共振”择时：当宽基与行业主题 20D 申赎同时为正时满仓行业 Top 3；否则降风险仓位至 30%，其余切入 30 年国债 ETF(511090)。",
        "universe": "sector_etf",
        "rebalance_days": 20,
        "top_n": 3,
        "max_single_weight": 0.35,
        "rank_factors": [
            {"factor": "flow_60d_pct", "weight": 0.6, "ascending": False},
            {"factor": "rs_60d", "weight": 0.4, "ascending": False},
        ],
        "asset_filters": [{"factor": "flow_20d_yi", "op": ">", "value": 0}],
        "market_gates": [
            {"factor": "broad_flow_20d_yi", "op": ">", "value": 0},
            {"factor": "sector_flow_20d_yi", "op": ">", "value": 0},
        ],
        "market_gate_logic": "all",
        "defensive_asset": "511090",
        "defensive_weight": 0.30,
        "fee_bps": 5.0,
    },
    {
        "id": "tpl_momentum_low_vol_60d",
        "name": "行业 ETF 60D 超额动量 + 低波动过滤",
        "strategy_type": "rule",
        "description": "每 40 个交易日从行业 ETF 中剔除 60D 跌势标的，按 60D 相对沪深 300 超额(60%) + 60D 低波动(40%) 选 Top 3。",
        "universe": "sector_etf",
        "rebalance_days": 40,
        "top_n": 3,
        "max_single_weight": 0.35,
        "rank_factors": [
            {"factor": "rs_60d", "weight": 0.6, "ascending": False},
            {"factor": "vol_60d", "weight": 0.4, "ascending": True},
        ],
        "asset_filters": [{"factor": "ret_60d", "op": ">", "value": -5}],
        "market_gates": [],
        "defensive_asset": "",
        "defensive_weight": 0.0,
        "fee_bps": 5.0,
    },
    {
        "id": "tpl_portfolio_rebalance",
        "name": "自定义持仓组合权重再平衡（含回撤压力测试）",
        "strategy_type": "fixed_weights",
        "description": "输入任意 A 股或 ETF 代码及目标权重，按设定周期（如 60 日）定期再平衡，可直观对比不同仓位配比的年化收益、夏普与最大回撤。",
        "universe": "custom",
        "custom_codes": ["300308.SZ", "300502.SZ", "588200", "513180", "513060"],
        "fixed_weights": {
            "300308.SZ": 0.20,
            "300502.SZ": 0.20,
            "588200": 0.20,
            "513180": 0.20,
            "513060": 0.10,
        },
        "rebalance_days": 60,
        "fee_bps": 10.0,
    },
]
