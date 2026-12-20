from __future__ import annotations

import json
import re
from typing import Any

from advisor.backtest.strategy import ASSET_FACTOR_RE, MARKET_FACTOR_RE, StrategySpec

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


def _extract_rebalance_days(raw: str) -> tuple[int, str]:
    """严格区分调仓周期（必须带“每”或明确“调仓/再平衡/轮动”后缀）与因子窗口（如“60日资金流”）。"""
    patterns = (
        r"每\s*(\d+)\s*(?:个?交易日|日|天|D|d)(?:\s*(?:调仓|再平衡|轮动))?",
        r"(\d+)\s*(?:个?交易日|日|天|D|d)\s*(?:调仓|再平衡|轮动)",
    )
    for pat in patterns:
        m = re.search(pat, raw)
        if m:
            days = max(1, min(252, int(m.group(1))))
            stripped = raw[: m.start()] + " " + raw[m.end() :]
            return days, stripped
    return 60, raw


def _extract_window_near(text: str, keywords: tuple[str, ...], default: int = 60) -> int:
    """仅从不含调仓周期的文本中，提取紧邻因子关键词的回看窗口天数（绝不与调仓周期串用）。"""
    for kw in keywords:
        m = re.search(rf"(\d+)\s*(?:个?交易日|日|天|D|d)\s*(?:的)?\s*[^，。；,;]*?{re.escape(kw)}", text)
        if m:
            w = int(m.group(1))
            if 2 <= w <= 250:
                return w
        m2 = re.search(rf"{re.escape(kw)}[^，。；,;]*?(\d+)\s*(?:个?交易日|日|天|D|d)", text)
        if m2:
            w = int(m2.group(1))
            if 2 <= w <= 250:
                return w
    return default


def validate_spec_factors(spec_dict: dict[str, Any]) -> list[str]:
    """白名单校验 StrategySpec 内所有因子名，防止 LLM 幻觉生成无效因子导致全 0 分退化。"""
    invalid: list[str] = []
    for item in spec_dict.get("rank_factors") or []:
        fac = str(item.get("factor") or "")
        if not ASSET_FACTOR_RE.fullmatch(fac):
            invalid.append(f"未知资产排序因子: {fac}")
    for item in spec_dict.get("asset_filters") or []:
        fac = str(item.get("factor") or "")
        if not ASSET_FACTOR_RE.fullmatch(fac):
            invalid.append(f"未知资产过滤因子: {fac}")
    for item in spec_dict.get("market_gates") or []:
        fac = str(item.get("factor") or "")
        if not MARKET_FACTOR_RE.fullmatch(fac):
            invalid.append(f"未知市场门禁因子: {fac}")
    return invalid


def parse_nl_strategy_heuristic(text: str, *, return_warnings: bool = False) -> dict[str, Any] | tuple[dict[str, Any], list[str]]:
    """零依赖确定性中文策略描述解析器，把口语规则编译为标准 StrategySpec JSON。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("策略描述不能为空")

    warnings: list[str] = []
    rebalance_days, factor_text = _extract_rebalance_days(raw)

    # 1. 检测自定义代码（使用 (?<!\d)...(?!\d) 支持中文与代码紧贴，如 "持有300308和300502"）
    all_codes = [c.upper() for c in re.findall(r"(?<!\d)(\d{6}(?:\.[A-Za-z]{2})?)(?!\d)", raw)]
    weight_pairs = re.findall(r"(?<!\d)(\d{6}(?:\.[A-Za-z]{2})?)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%", raw)

    # 支持显式百分比权重（如 "300308 30%, 588200 20%"）
    if weight_pairs:
        fixed = {}
        for code, pct in weight_pairs:
            w = round(float(pct) / 100.0, 4)
            if w > 0:
                fixed[code.upper()] = w
        spec = StrategySpec(
            name=f"自定义权重组合（{len(fixed)}标的 · {rebalance_days}日再平衡）",
            strategy_type="fixed_weights",
            description=raw,
            universe="custom",
            custom_codes=list(fixed.keys()),
            fixed_weights=fixed,
            rebalance_days=rebalance_days,
            fee_bps=10.0,
        ).to_dict()
        return (spec, warnings) if return_warnings else spec

    # 支持“持有300308和300502各一半 / 等权 / 平均”直接生成等权 fixed_weights
    non_bond_codes = list(dict.fromkeys(c for c in all_codes if not c.startswith("511090")))
    if non_bond_codes and any(k in raw for k in ("各一半", "等权", "平均", "各占一半", "平分", "固定持有", "买入持有")):
        each = round(1.0 / len(non_bond_codes), 4)
        fixed = {c: each for c in non_bond_codes}
        spec = StrategySpec(
            name=f"自定义等权组合（{len(fixed)}标的 · {rebalance_days}日再平衡）",
            strategy_type="fixed_weights",
            description=raw,
            universe="custom",
            custom_codes=non_bond_codes,
            fixed_weights=fixed,
            rebalance_days=rebalance_days,
            fee_bps=10.0,
        ).to_dict()
        return (spec, warnings) if return_warnings else spec

    # 2. 规则选股/轮动策略解析（排除 60D / 20日 等周期词误匹配为 Top N）
    top_m = (
        re.search(r"(?:前|Top|top)\s*(\d{1,2})(?!\s*[Dd日天%])", raw)
        or re.search(r"选(?:取|择)?\s*(\d{1,2})\s*(?:名|只|个)(?!\s*[Dd日天%])", raw)
    )
    top_n = max(1, min(20, int(top_m.group(1)))) if top_m else (len(non_bond_codes) if len(non_bond_codes) >= 1 and "持有" in raw else 3)

    universe = "sector_etf"
    if len(non_bond_codes) >= 1 and "行业" not in raw and "宽基" not in raw:
        universe = "custom"
    elif "宽基" in raw and "行业" not in raw:
        universe = "broad_etf"
    elif "全部" in raw or "全市场" in raw:
        universe = "all_etf"

    # 若用户只写了 "持有300308和300502" 无其他规则词，直接按等权固定组合理解
    has_rule_words = any(k in raw for k in ("资金", "申赎", "净流入", "超额", "动量", "涨幅", "低波", "超跌", "反转", "共振", "前", "Top", "top", "沪深300"))
    if universe == "custom" and non_bond_codes and not has_rule_words:
        each = round(1.0 / len(non_bond_codes), 4)
        spec = StrategySpec(
            name=f"自定义组合（{len(non_bond_codes)}标的 · {rebalance_days}日再平衡）",
            strategy_type="fixed_weights",
            description=raw,
            universe="custom",
            custom_codes=non_bond_codes,
            fixed_weights={c: each for c in non_bond_codes},
            rebalance_days=rebalance_days,
            fee_bps=10.0,
        ).to_dict()
        return (spec, warnings) if return_warnings else spec

    # 3. 排序因子（仅从剥离了调仓周期的 factor_text 中提取窗口天数）
    rank_factors: list[dict[str, Any]] = []
    if any(k in factor_text for k in ("资金", "申赎", "净流入")):
        w = _extract_window_near(factor_text, ("资金", "申赎", "净流入"), default=60)
        rank_factors.append({"factor": f"flow_{w}d_pct", "weight": 0.6, "ascending": False})
    if any(k in factor_text for k in ("超额", "相对", "RS", "强弱")):
        w = _extract_window_near(factor_text, ("超额", "相对", "RS", "强弱"), default=60)
        rank_factors.append({"factor": f"rs_{w}d", "weight": 0.4, "ascending": False})
    elif any(k in factor_text for k in ("动量", "涨幅", "强势")):
        w = _extract_window_near(factor_text, ("动量", "涨幅", "强势"), default=60)
        rank_factors.append({"factor": f"ret_{w}d", "weight": 0.5, "ascending": False})
    if any(k in factor_text for k in ("低波", "低波动", "稳健")):
        w = _extract_window_near(factor_text, ("低波", "低波动", "稳健"), default=60)
        rank_factors.append({"factor": f"vol_{w}d", "weight": 0.4, "ascending": True})
    if any(k in factor_text for k in ("超跌", "反转", "回撤大", "低吸")):
        w = _extract_window_near(factor_text, ("超跌", "反转", "回撤", "低吸"), default=120)
        rank_factors.append({"factor": f"dd_from_high_{w}d", "weight": 0.5, "ascending": True})
    if not rank_factors:
        rank_factors = [{"factor": "flow_60d_pct", "weight": 1.0, "ascending": False}]

    # 4. 资产过滤
    asset_filters: list[dict[str, Any]] = []
    if any(k in factor_text for k in ("净流入", "申赎为正", "资金转正")):
        w = _extract_window_near(factor_text, ("净流入", "申赎为正", "资金转正"), default=60)
        asset_filters.append({"factor": f"flow_{w}d_yi", "op": ">", "value": 0})
    if any(k in factor_text for k in ("趋势向上", "动量为正", "涨幅大于0", "上涨")) and "沪深300" not in factor_text:
        w = _extract_window_near(factor_text, ("趋势向上", "动量为正", "涨幅大于0", "上涨"), default=60)
        asset_filters.append({"factor": f"ret_{w}d", "op": ">", "value": 0})

    # 5. 市场级门禁与防御切换（补齐“向上 / 站上 / 多头 / 趋势向上”）
    market_gates: list[dict[str, Any]] = []
    if "共振" in factor_text or ("宽基" in factor_text and "行业" in factor_text and any(k in factor_text for k in ("转正", "流入", "合力"))):
        w_m = _extract_window_near(factor_text, ("共振", "宽基", "行业"), default=20)
        market_gates.append({"factor": f"broad_flow_{w_m}d_yi", "op": ">", "value": 0})
        market_gates.append({"factor": f"sector_flow_{w_m}d_yi", "op": ">", "value": 0})
    elif "沪深300" in factor_text and any(k in factor_text for k in ("向上", "走强", "大于0", "多头", "站上", "跌破", "向下", "趋势")):
        w_h = _extract_window_near(factor_text, ("沪深300", "趋势"), default=60)
        market_gates.append({"factor": f"hs300_ret_{w_h}d", "op": ">", "value": 0})

    defensive_asset = "511090" if any(k in raw for k in ("国债", "债券", "511090")) else ""
    def_w = 0.0
    if any(k in raw for k in ("半仓", "一半")):
        def_w = 0.5
    elif "三成" in raw or "30%" in raw:
        def_w = 0.3

    # 检测用户是否提到了当前暂不支持的回测因子，显式透出 unparsed_warnings
    for unsupported in ("PE", "PB", "ROE", "MACD", "RSI", "KDJ", "换手率", "解禁"):
        if re.search(rf"(?<![A-Za-z]){unsupported}(?![A-Za-z])", raw, re.IGNORECASE):
            warnings.append(f"提示：当前通用回测面板暂不支持「{unsupported}」日频因子，该条件未自动写入规则，请核对下方 JSON。")

    spec = StrategySpec(
        name=raw[:26] + ("…" if len(raw) > 26 else ""),
        strategy_type="rule",
        description=raw,
        universe=universe,
        custom_codes=non_bond_codes if universe == "custom" else [],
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
    return (spec, warnings) if return_warnings else spec


def compile_nl_strategy(
    text: str,
    *,
    db: Any = None,
    secrets: Any = None,
    client: Any = None,
    profile_id: str = "",
) -> dict[str, Any]:
    """确定性规则编译 + 可选大模型编译（强制白名单校验，发现幻觉因子自动拒绝并回退）。"""
    fallback, h_warnings = parse_nl_strategy_heuristic(text, return_warnings=True)
    if not profile_id or db is None or client is None:
        return {"spec": fallback, "compiler": "heuristic", "unparsed_warnings": h_warnings}
    profile = db.get_profile(profile_id)
    if not profile or not profile.get("enabled"):
        return {"spec": fallback, "compiler": "heuristic", "unparsed_warnings": h_warnings}
    from advisor.llm.agy_cli import is_keyless_profile

    api_key = None if is_keyless_profile(profile) else (secrets.get(profile_id) if secrets else None)
    if not api_key and not is_keyless_profile(profile):
        return {"spec": fallback, "compiler": "heuristic", "unparsed_warnings": h_warnings}

    schema_hint = {
        "asset_factors": [f["key"] for f in SUPPORTED_ASSET_FACTORS],
        "market_factors": [f["key"] for f in SUPPORTED_MARKET_FACTORS],
        "example": fallback,
    }
    sys_prompt = (
        "你是策略编译器。请把用户的中文交易/轮动策略描述，严格翻译为单一 JSON 对象（不要输出任何 Markdown 代码块或解释）。"
        "严禁编造不在白名单内的因子名。"
        f"可用资产因子与市场因子白名单：{json.dumps(schema_hint, ensure_ascii=False)}"
    )
    try:
        raw_out, _ = client.complete(
            profile,
            api_key,
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": text}],
            module_name="backtest_nl_compiler",
            prompt_version="backtest-nl-1.1",
            input_summary=text[:120],
            response_format="json",
        )
        m = re.search(r"\{[\s\S]*\}", raw_out or "")
        parsed = json.loads(m.group(0)) if m else json.loads(raw_out)
        spec = StrategySpec.from_dict(parsed).to_dict()
        invalid_factors = validate_spec_factors(spec)
        if invalid_factors:
            return {
                "spec": fallback,
                "compiler": "heuristic_fallback_invalid_llm_factors",
                "unparsed_warnings": [*h_warnings, f"大模型输出了不支持的因子（已拒绝并回退确定性解析）：{'；'.join(invalid_factors)}"],
            }
        return {"spec": spec, "compiler": f"llm:{profile_id}", "unparsed_warnings": h_warnings}
    except Exception:
        return {"spec": fallback, "compiler": "heuristic_fallback", "unparsed_warnings": h_warnings}
