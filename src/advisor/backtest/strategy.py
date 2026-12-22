from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

from advisor.backtest.data_feed import PanelData

VALID_OPS = frozenset({">", ">=", "<", "<=", "==", "!="})
ASSET_FACTOR_RE = re.compile(r"^(?:(?:ret|rs|vol|dd_from_high)_(\d+)d|flow_(\d+)d_(?:yi|pct))$")
MARKET_FACTOR_RE = re.compile(r"^(?:(?:broad_flow|sector_flow)_(\d+)d_yi|hs300_ret_(\d+)d)$")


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


def _to_float_strict(val: Any, field_name: str, default: float | None = None) -> float:
    if val is None or val == "":
        if default is not None:
            return default
        raise ValueError(f"策略配置字段 {field_name} 不能为空")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"策略配置字段 {field_name} 必须为数字，收到：{val!r}") from exc
    if num != num:  # NaN
        raise ValueError(f"策略配置字段 {field_name} 不能为 NaN")
    return num


def _to_int_strict(val: Any, field_name: str, default: int | None = None) -> int:
    if val is None or val == "":
        if default is not None:
            return default
        raise ValueError(f"策略配置字段 {field_name} 不能为空")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"策略配置字段 {field_name} 必须为整数，收到：{val!r}") from exc


def extract_factor_lookback(factor: str) -> int:
    """从因子名提取所需最大历史回看天数（如 ret_120d -> 120, flow_60d_pct -> 60）。"""
    m = ASSET_FACTOR_RE.fullmatch(str(factor or "").strip()) or MARKET_FACTOR_RE.fullmatch(str(factor or "").strip())
    if not m:
        return 0
    for g in m.groups():
        if g and g.isdigit():
            return int(g)
    return 0


@dataclass
class StrategySpec:
    """通用声明式策略规范：支持任意标的池、市场择时门禁、多因子过滤、多因子加权排序、再平衡与风控配置。"""

    name: str
    strategy_type: str = "rule"  # "rule" | "fixed_weights" | registered custom plugin name
    description: str = ""
    universe: str = "sector_etf"  # "sector_etf" | "broad_etf" | "all_etf" | "custom"
    custom_codes: list[str] = field(default_factory=list)
    rebalance_days: int = 20
    top_n: int = 3
    max_single_weight: float = 0.40
    rank_factors: list[dict[str, Any]] = field(default_factory=list)
    asset_filters: list[dict[str, Any]] = field(default_factory=list)
    market_gates: list[dict[str, Any]] = field(default_factory=list)
    market_gate_logic: str = "all"
    defensive_asset: str = ""
    defensive_weight: float = 0.0
    fixed_weights: dict[str, float] = field(default_factory=dict)
    fee_bps: float = 5.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StrategySpec":
        if not isinstance(data, dict):
            raise ValueError("策略配置必须为 JSON 对象")

        raw_rank = data.get("rank_factors") or []
        if not isinstance(raw_rank, list):
            raise ValueError("rank_factors 必须为列表")
        rank_factors: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_rank):
            if not isinstance(item, dict) or not str(item.get("factor") or "").strip():
                raise ValueError(f"rank_factors[{idx}] 缺少有效 factor")
            rank_factors.append({
                "factor": str(item["factor"]).strip(),
                "weight": _to_float_strict(item.get("weight"), f"rank_factors[{idx}].weight", default=1.0),
                "ascending": bool(item.get("ascending", False)),
            })

        def _parse_rules(raw_rules: Any, field_name: str) -> list[dict[str, Any]]:
            if raw_rules is None:
                return []
            if not isinstance(raw_rules, list):
                raise ValueError(f"{field_name} 必须为列表")
            parsed: list[dict[str, Any]] = []
            for idx, item in enumerate(raw_rules):
                if not isinstance(item, dict) or not str(item.get("factor") or "").strip():
                    raise ValueError(f"{field_name}[{idx}] 缺少有效 factor")
                op = str(item.get("op") or ">").strip()
                if op not in VALID_OPS:
                    raise ValueError(f"{field_name}[{idx}].op 非法：{op!r}（仅支持 {sorted(VALID_OPS)}）")
                parsed.append({
                    "factor": str(item["factor"]).strip(),
                    "op": op,
                    "value": _to_float_strict(item.get("value"), f"{field_name}[{idx}].value", default=0.0),
                })
            return parsed

        asset_filters = _parse_rules(data.get("asset_filters"), "asset_filters")
        market_gates = _parse_rules(data.get("market_gates"), "market_gates")

        raw_fixed = data.get("fixed_weights") or {}
        if not isinstance(raw_fixed, dict):
            raise ValueError("fixed_weights 必须为 {代码: 权重} 对象")
        fixed_weights: dict[str, float] = {}
        for k, v in raw_fixed.items():
            w = _to_float_strict(v, f"fixed_weights[{k}]")
            if w < 0:
                raise ValueError(f"fixed_weights[{k}] 权重不能为负数")
            if w > 0:
                fixed_weights[str(k).strip()] = w

        raw_codes = data.get("custom_codes") or []
        if not isinstance(raw_codes, list):
            raise ValueError("custom_codes 必须为代码列表")

        rebalance_days = _to_int_strict(data.get("rebalance_days"), "rebalance_days", default=20)
        if rebalance_days < 1:
            raise ValueError("rebalance_days 必须 >= 1")
        top_n = _to_int_strict(data.get("top_n"), "top_n", default=3)
        if top_n < 1:
            raise ValueError("top_n 必须 >= 1")
        max_single = _to_float_strict(data.get("max_single_weight"), "max_single_weight", default=0.40)
        if not (0.01 <= max_single <= 1.0):
            raise ValueError("max_single_weight 须在 0.01–1.0 之间")
        def_weight = _to_float_strict(data.get("defensive_weight"), "defensive_weight", default=0.0)
        if not (0.0 <= def_weight <= 1.0):
            raise ValueError("defensive_weight 须在 0.0–1.0 之间")
        fee_bps = _to_float_strict(data.get("fee_bps"), "fee_bps", default=5.0)
        if fee_bps < 0 or fee_bps > 500:
            raise ValueError("fee_bps 须在 0–500 bps 合理区间内")

        return cls(
            name=str(data.get("name") or "未命名策略").strip(),
            strategy_type=str(data.get("strategy_type") or "rule").strip(),
            description=str(data.get("description") or "").strip(),
            universe=str(data.get("universe") or "sector_etf").strip(),
            custom_codes=[str(c).strip() for c in raw_codes if str(c).strip()],
            rebalance_days=rebalance_days,
            top_n=top_n,
            max_single_weight=max_single,
            rank_factors=rank_factors,
            asset_filters=asset_filters,
            market_gates=market_gates,
            market_gate_logic=str(data.get("market_gate_logic") or "all").lower(),
            defensive_asset=str(data.get("defensive_asset") or "").strip(),
            defensive_weight=def_weight,
            fixed_weights=fixed_weights,
            fee_bps=fee_bps,
        )

    def required_warmup_days(self) -> int:
        """根据策略实际引用的全部因子自动计算所需最小历史预热交易日数。"""
        if self.strategy_type == "fixed_weights" or self.fixed_weights:
            return 0
        max_w = 0
        for item in self.rank_factors:
            max_w = max(max_w, extract_factor_lookback(item.get("factor", "")))
        for item in self.asset_filters:
            max_w = max(max_w, extract_factor_lookback(item.get("factor", "")))
        for item in self.market_gates:
            max_w = max(max_w, extract_factor_lookback(item.get("factor", "")))
        if not self.rank_factors and not self.asset_filters and not self.market_gates:
            return 60
        return max_w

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
            resolved = []
            for raw in self.spec.custom_codes:
                code = panel.resolve_code(raw)
                if code and code not in resolved:
                    resolved.append(code)
            return resolved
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
        # 1. 固定权重再平衡策略（统一使用 panel.resolve_code 消除 300308 vs 300308.SZ、588200.SH vs 588200 后缀失配）
        if self.spec.strategy_type == "fixed_weights" or self.spec.fixed_weights:
            valid: dict[str, float] = {}
            missing_keys: list[str] = []
            for raw_k, w in self.spec.fixed_weights.items():
                resolved = panel.resolve_code(raw_k)
                if not resolved:
                    missing_keys.append(raw_k)
                    continue
                if panel.close[resolved][idx] and panel.day_status(resolved, idx) != "unlisted":
                    valid[resolved] = round(valid.get(resolved, 0.0) + w, 6)
            total_w = sum(valid.values())
            if total_w > 1.0:
                valid = {c: round(w / total_w, 6) for c, w in valid.items()}
            miss_note = f"（未匹配代码：{','.join(missing_keys)}）" if missing_keys else ""
            return valid, f"固定目标权重再平衡（持仓 {sum(valid.values())*100:.1f}%，现金 {(1-sum(valid.values()))*100:.1f}%）{miss_note}"

        # 2. 市场级择时门禁
        gate_passed, gate_notes = self._check_market_gates(panel, idx)
        risk_budget = 1.0 if gate_passed else self.spec.defensive_weight

        # 3. 候选池 + 过滤未上市/真实停牌标的（N5）+ 资产过滤规则
        candidates = self._candidate_codes(panel)
        passed_codes: list[str] = []
        for c in candidates:
            px = panel.close.get(c, [None])[idx]
            if px is None or px <= 0:
                continue
            if panel.day_status(c, idx) in ("unlisted", "suspended"):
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

        # 4. 多因子横截面排名打分（仅对有有效因子值的标的参与打分）
        rank_factors = self.spec.rank_factors or [{"factor": "flow_60d_pct", "weight": 1.0, "ascending": False}]
        scores: dict[str, float] = {c: 0.0 for c in passed_codes}
        has_any_factor: dict[str, bool] = {c: False for c in passed_codes}
        if passed_codes:
            for rf in rank_factors:
                fac = str(rf.get("factor") or "")
                w = float(rf.get("weight", 1.0))
                asc = bool(rf.get("ascending", False))
                valid_vals = []
                for c in passed_codes:
                    v = panel.factor_value(c, idx, fac)
                    if v is not None:
                        valid_vals.append((c, v))
                        has_any_factor[c] = True
                if not valid_vals:
                    continue
                valid_vals.sort(key=lambda x: x[1], reverse=not asc)
                m = len(valid_vals)
                for rank_i, (c, _) in enumerate(valid_vals):
                    scores[c] += ((m - rank_i) / m) * w

        scorable = [c for c in passed_codes if has_any_factor[c]]
        ranked = sorted(scorable, key=lambda c: scores[c], reverse=True)
        picked = ranked[: self.spec.top_n]

        weights: dict[str, float] = {}
        if picked and risk_budget > 0:
            raw_each = min(self.spec.max_single_weight, risk_budget / len(picked))
            for c in picked:
                weights[c] = round(raw_each, 6)

        allocated = sum(weights.values())
        rem = max(0.0, 1.0 - allocated)
        def_code = panel.resolve_code(self.spec.defensive_asset) if self.spec.defensive_asset else None
        if rem > 1e-4 and def_code and panel.close[def_code][idx] and panel.day_status(def_code, idx) != "unlisted":
            weights[def_code] = round(weights.get(def_code, 0.0) + rem, 6)

        gate_txt = (f"门禁({'通过' if gate_passed else '触发防御'}：" + " ".join(gate_notes) + ") · ") if gate_notes else ""
        picked_names = [panel.assets[c]["name"] for c in picked if c in panel.assets]
        cash_pct = max(0.0, 1.0 - sum(weights.values())) * 100.0
        cash_txt = f" · 现金 {cash_pct:.0f}%" if cash_pct >= 1.0 else ""
        note = f"{gate_txt}入选 {len(picked)}/{len(candidates)}：{'、'.join(picked_names) or '空仓防御'}{cash_txt}"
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


# 开箱即用的声明式策略模板（按近 3 年 20 相位实证稳健度排序）
BUILTIN_STRATEGY_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "tpl_broad_sector_resonance",
        "name": "宽基托底 × 行业 ETF 共振择时（20日轮动）",
        "strategy_type": "rule",
        "description": "推荐基准：当宽基与行业主题 20D 申赎同时为正时满仓行业 Top 3；否则降风险仓位至 30%，其余切入 30 年国债 ETF(511090)。",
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
        "id": "tpl_global_ortho_momentum",
        "name": "全球正交 7 大类动量轮动（含中韩半导体 + 30年国债防御）",
        "strategy_type": "rule",
        "description": "跨资产进攻引擎：在沪深300/红利/中韩半导体(513310)/纳指(513100)/恒生科技(513180)/黄金(518880) 6 个低相关进攻资产中，每 20 日按 20D/60D 复合动量 + 低波选 Top 3（要求 20D 动量 > 0），空余仓位自动切入 30 年国债(511090)。",
        "universe": "custom",
        "custom_codes": ["510300", "510880", "513310", "513100", "513180", "518880", "511090"],
        "rebalance_days": 20,
        "top_n": 3,
        "max_single_weight": 0.40,
        "rank_factors": [
            {"factor": "ret_20d", "weight": 0.40, "ascending": False},
            {"factor": "ret_60d", "weight": 0.30, "ascending": False},
            {"factor": "vol_60d", "weight": 0.30, "ascending": True},
        ],
        "asset_filters": [{"factor": "ret_20d", "op": ">", "value": 0}],
        "market_gates": [],
        "defensive_asset": "511090",
        "defensive_weight": 0.0,
        "fee_bps": 5.0,
    },
    {
        "id": "tpl_all_weather_cross_asset",
        "name": "跨资产风险平价全天候底仓（债+红利+金+中韩半导体+纳指）",
        "strategy_type": "fixed_weights",
        "description": "稳健底仓基准（近 3 年 20 相位夏普约 1.67、最大回撤约 -5.3%）：按低波风险预算配置 30 年国债 40% + 红利 20% + 沪深300 15% + 黄金 10% + 纳指 10% + 中韩半导体 5%，每 60 日再平衡。",
        "universe": "custom",
        "custom_codes": ["511090", "510880", "510300", "518880", "513100", "513310"],
        "fixed_weights": {
            "511090": 0.40,
            "510880": 0.20,
            "510300": 0.15,
            "518880": 0.10,
            "513100": 0.10,
            "513310": 0.05,
        },
        "rebalance_days": 60,
        "fee_bps": 5.0,
    },
    {
        "id": "tpl_momentum_low_vol_60d",
        "name": "行业 ETF 60D 超额动量 + 低波动过滤",
        "strategy_type": "rule",
        "description": "每 40 个交易日从行业 ETF 中剔除 60D 深度跌势标的，按 60D 相对沪深 300 超额(60%) + 60D 低波动(40%) 选 Top 3。",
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
        "id": "tpl_etf_flow_60d",
        "name": "行业 ETF 60D 资金流 Top 3（无门禁对照反例）",
        "strategy_type": "rule",
        "description": "对照反例：无大盘择时门禁，每 60 日盲追 60D 净申赎率前 3（A 股行业 ETF 单纯追高申赎易买在拥挤尾部，用于对比择时门禁价值）。",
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
