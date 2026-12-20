from __future__ import annotations

import json
import re
from typing import Any

from advisor.backtest.strategy import StrategySpec

SUPPORTED_ASSET_FACTORS: list[dict[str, str]] = [
    {"key": "flow_60d_pct", "label": "60D 净申赎率(%)"},
    {"key": "flow_20d_pct", "label": "20D 净申赎率(%)"},
    {"key": "flow_120d_pct", "label": "120D 净申赎率(%)"},
    {"key": "flow_60d_yi", "label": "60D 净申赎额(亿)"},
    {"key": "flow_20d_yi", "label": "20D 净申赎额(亿)"},
    {"key": "rs_60d", "label": "60D 相对沪深300超额(%)"},
    {"key": "rs_120d", "label": "120D 相对沪深300超额(%)"},
    {"key": "rs_20d", "label": "20D 相对沪深300超额(%)"},
    {"key": "ret_60d", "label": "60D 区间收益率(%)"},
    {"key": "ret_120d", "label": "120D 区间收益率(%)"},
    {"key": "ret_20d", "label": "20D 区间收益率(%)"},
    {"key": "dd_from_high_120d", "label": "距120D高点回撤(%)"},
    {"key": "vol_60d", "label": "60D 年化波动率(%)"},
]

SUPPORTED_MARKET_FACTORS: list[dict[str, str]] = [
    {"key": "broad_flow_20d_yi", "label": "宽基ETF 20D累计净申赎(亿)"},
    {"key": "broad_flow_60d_yi", "label": "宽基ETF 60D累计净申赎(亿)"},
    {"key": "sector_flow_20d_yi", "label": "行业ETF 20D累计净申赎(亿)"},
    {"key": "sector_flow_60d_yi", "label": "行业ETF 60D累计净申赎(亿)"},
    {"key": "hs300_ret_20d", "label": "沪深300 20D涨跌幅(%)"},
    {"key": "hs300_ret_60d", "label": "沪深300 60D涨跌幅(%)"},
]


def parse_nl_strategy_heuristic(text: str) -> dict[str, Any]:
    """零依赖确定性中文策略描述解析器，把口语规则编译为标准 StrategySpec JSON。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("策略描述不能为空")

    # 1. 检测是否为自定义固定权重组合（如 "300308 30%, 588200 20%"）
    weight_pairs = re.findall(r"(\d{6}(?:\.[A-Za-z]{2})?)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%", raw)
    rebal_m = re.search(r"每?\s*(\d+)\s*(?:个?交易日|日|天)\s*(?:调仓|再平衡|轮动)?", raw)
    rebalance_days = int(rebal_m.group(1)) if rebal_m else 60

    if weight_pairs:
        fixed = {}
        for code, pct in weight_pairs:
            w = round(float(pct) / 100.0, 4)
            if w > 0:
                fixed[code.upper()] = w
        return StrategySpec(
            name=f"自定义权重组合（{len(fixed)}标的 · {rebalance_days}日再平衡）",
            strategy_type="fixed_weights",
            description=raw,
            universe="custom",
            custom_codes=list(fixed.keys()),
            fixed_weights=fixed,
            rebalance_days=rebalance_days,
            fee_bps=10.0,
        ).to_dict()

    # 2. 规则选股/轮动策略解析（排除 60D / 20日 等周期词误匹配为 Top N）
    top_m = (
        re.search(r"(?:前|Top|top)\s*(\d{1,2})(?!\s*[Dd日天%])", raw)
        or re.search(r"选(?:取|择)?\s*(\d{1,2})\s*(?:名|只|个)(?!\s*[Dd日天%])", raw)
    )
    top_n = max(1, min(20, int(top_m.group(1)))) if top_m else 3

    universe = "sector_etf"
    custom_codes = re.findall(r"\b\d{6}(?:\.[A-Za-z]{2})?\b", raw)
    if "宽基" in raw and "行业" not in raw:
        universe = "broad_etf"
    elif "全部" in raw or "全市场" in raw:
        universe = "all_etf"
    elif len(custom_codes) >= 2 and "511090" not in custom_codes:
        universe = "custom"

    # 排序因子
    rank_factors: list[dict[str, Any]] = []
    if any(k in raw for k in ("资金", "申赎", "净流入")):
        w = 120 if "120" in raw else (20 if "20" in raw and "60" not in raw else 60)
        rank_factors.append({"factor": f"flow_{w}d_pct", "weight": 0.6, "ascending": False})
    if any(k in raw for k in ("超额", "相对", "RS", "强弱")):
        w = 120 if "120" in raw else (20 if "20" in raw and "60" not in raw else 60)
        rank_factors.append({"factor": f"rs_{w}d", "weight": 0.4, "ascending": False})
    elif any(k in raw for k in ("动量", "涨幅", "强势")):
        w = 120 if "120" in raw else (20 if "20" in raw and "60" not in raw else 60)
        rank_factors.append({"factor": f"ret_{w}d", "weight": 0.5, "ascending": False})
    if any(k in raw for k in ("低波", "低波动", "稳健")):
        rank_factors.append({"factor": "vol_60d", "weight": 0.4, "ascending": True})
    if any(k in raw for k in ("超跌", "反转", "回撤大", "低吸")):
        rank_factors.append({"factor": "dd_from_high_120d", "weight": 0.5, "ascending": True})
    if not rank_factors:
        rank_factors = [{"factor": "flow_60d_pct", "weight": 1.0, "ascending": False}]

    # 资产过滤
    asset_filters: list[dict[str, Any]] = []
    if any(k in raw for k in ("净流入", "申赎为正", "资金转正")):
        w = 20 if "20" in raw and "60" not in raw else 60
        asset_filters.append({"factor": f"flow_{w}d_yi", "op": ">", "value": 0})
    if any(k in raw for k in ("趋势向上", "动量为正", "涨幅大于0", "上涨")):
        asset_filters.append({"factor": "ret_60d", "op": ">", "value": 0})

    # 市场级门禁与防御切换
    market_gates: list[dict[str, Any]] = []
    if "共振" in raw or ("宽基" in raw and "行业" in raw and any(k in raw for k in ("转正", "流入", "合力"))):
        market_gates.append({"factor": "broad_flow_20d_yi", "op": ">", "value": 0})
        market_gates.append({"factor": "sector_flow_20d_yi", "op": ">", "value": 0})
    elif "沪深300" in raw and any(k in raw for k in ("跌破", "向下", "大于0", "走强")):
        market_gates.append({"factor": "hs300_ret_60d", "op": ">", "value": 0})

    defensive_asset = "511090" if any(k in raw for k in ("国债", "债券", "511090")) else ""
    def_w = 0.0
    if any(k in raw for k in ("半仓", "一半")):
        def_w = 0.5
    elif "三成" in raw or "30%" in raw:
        def_w = 0.3

    return StrategySpec(
        name=raw[:26] + ("…" if len(raw) > 26 else ""),
        strategy_type="rule",
        description=raw,
        universe=universe,
        custom_codes=custom_codes if universe == "custom" else [],
        rebalance_days=rebalance_days,
        top_n=top_n,
        max_single_weight=round(min(0.5, max(0.25, 1.0 / max(1, top_n) + 0.05)), 2),
        rank_factors=rank_factors,
        asset_filters=asset_filters,
        market_gates=market_gates,
        defensive_asset=defensive_asset,
        defensive_weight=def_w,
        fee_bps=5.0,
    ).to_dict()


def compile_nl_strategy(
    text: str,
    *,
    db: Any = None,
    secrets: Any = None,
    client: Any = None,
    profile_id: str = "",
) -> dict[str, Any]:
    """优先按确定性规则编译；若指定了可用大模型 profile，则由大模型编译更复杂的自然语言策略并回退兜底。"""
    fallback = parse_nl_strategy_heuristic(text)
    if not profile_id or db is None or client is None:
        return {"spec": fallback, "compiler": "heuristic"}
    profile = db.get_profile(profile_id)
    if not profile or not profile.get("enabled"):
        return {"spec": fallback, "compiler": "heuristic"}
    from advisor.llm.agy_cli import is_keyless_profile

    api_key = None if is_keyless_profile(profile) else (secrets.get(profile_id) if secrets else None)
    if not api_key and not is_keyless_profile(profile):
        return {"spec": fallback, "compiler": "heuristic"}

    schema_hint = {
        "asset_factors": [f["key"] for f in SUPPORTED_ASSET_FACTORS],
        "market_factors": [f["key"] for f in SUPPORTED_MARKET_FACTORS],
        "example": fallback,
    }
    sys_prompt = (
        "你是策略编译器。请把用户的中文交易/轮动策略描述，严格翻译为单一 JSON 对象（不要输出任何 Markdown 代码块或解释）。"
        f"可用资产因子与市场因子白名单：{json.dumps(schema_hint, ensure_ascii=False)}"
    )
    try:
        raw_out, _ = client.complete(
            profile,
            api_key,
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": text}],
            module_name="backtest_nl_compiler",
            prompt_version="backtest-nl-1.0",
            input_summary=text[:120],
            response_format="json",
        )
        m = re.search(r"\{[\s\S]*\}", raw_out or "")
        parsed = json.loads(m.group(0)) if m else json.loads(raw_out)
        spec = StrategySpec.from_dict(parsed).to_dict()
        return {"spec": spec, "compiler": f"llm:{profile_id}"}
    except Exception:
        return {"spec": fallback, "compiler": "heuristic_fallback"}
