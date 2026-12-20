from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from advisor.connectors.eastmoney_connector import EastmoneyConnector


@dataclass
class IndustryObservation:
    source_industry: str
    dates: list[str]
    daily_returns: list[float]
    amounts_billion: list[float]
    moneyflows_billion: list[float]


def _number(value: object, target: str = "亿") -> float:
    text = str(value or "").replace(",", "").strip()
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    if not match:
        return 0.0
    value_num = float(match.group())
    if "%" in text:
        return value_num
    if target == "亿":
        if "万亿" in text:
            return value_num * 10000
        if "万" in text and "亿" not in text:
            return value_num / 10000
    return value_num


def parse_industry_tables(response: dict) -> list[IndustryObservation]:
    tables = (((response.get("data") or {}).get("searchDataResultDTO") or {}).get("dataTableDTOList") or [])
    observations: list[IndustryObservation] = []
    for item in tables:
        table = item.get("table") or {}
        names = {str(k): str(v) for k, v in (item.get("nameMap") or {}).items()}
        metric_codes = {name: code for code, name in names.items()}
        returns = table.get(metric_codes.get("涨跌幅", ""), [])
        if not returns:
            continue
        amounts = table.get(metric_codes.get("成交额", ""), [])
        flows = table.get(metric_codes.get("主力净流入资金", ""), [])
        source = normalize_industry_name(str(item.get("entityName") or ""))
        observations.append(IndustryObservation(
            source_industry=source,
            dates=[str(x).replace("(日)", "") for x in table.get("headName", [])],
            daily_returns=[_number(x, "%") for x in returns],
            amounts_billion=[_number(x) for x in amounts],
            moneyflows_billion=[_number(x) for x in flows],
        ))
    return observations


def normalize_industry_name(value: str) -> str:
    """Normalize Eastmoney/Shenwan display names to mapping keys.

    Eastmoney often returns names such as ``白酒Ⅱ(申万)`` or ``IT服务Ⅱ(申万)``.
    The project mapping uses plain names like ``白酒`` and ``IT服务``.
    """
    text = re.sub(r"[（(]申万[）)]", "", str(value or "")).strip()
    text = re.sub(r"[ⅠⅡⅢⅣⅤ]+$", "", text).strip()
    return text


def _compound(values: list[float]) -> float:
    result = 1.0
    for value in values:
        result *= 1 + value / 100
    return (result - 1) * 100


def score_observation(obs: IndustryObservation, benchmark_return: float = 3.44) -> dict:
    latest = obs.daily_returns[0] if obs.daily_returns else 0.0
    cumulative = _compound(list(reversed(obs.daily_returns)))
    amount = obs.amounts_billion[0] if obs.amounts_billion else 0.0
    previous_amounts = obs.amounts_billion[1:]
    amount_ratio = amount / (sum(previous_amounts) / len(previous_amounts)) if amount and previous_amounts else 1.0
    flow = obs.moneyflows_billion[0] if obs.moneyflows_billion else 0.0
    flow_intensity = flow / amount * 100 if amount else 0.0
    trend = max(0.0, min(100.0, 50 + cumulative * 2.0 + latest * 1.5))
    relative = max(0.0, min(100.0, 50 + (cumulative - benchmark_return) * 2.5))
    moneyflow = max(0.0, min(100.0, 50 + flow_intensity * 6 + (amount_ratio - 1) * 20))
    risk = max(0.0, min(100.0, max(cumulative - 10, 0) * 4 + max(latest - 5, 0) * 5))
    total = max(0.0, min(100.0, .35 * trend + .30 * relative + .25 * moneyflow + .10 * 50 - .10 * risk))
    return {
        "latest_return": round(latest, 4), "short_return": round(cumulative, 4),
        "amount_billion": round(amount, 4), "amount_ratio": round(amount_ratio, 4),
        "moneyflow_billion": round(flow, 4), "moneyflow_intensity": round(flow_intensity, 4),
        "trend_score": round(trend, 2), "relative_strength_score": round(relative, 2),
        "moneyflow_score": round(moneyflow, 2), "risk_score": round(risk, 2),
        "total_score": round(total, 2), "dates": obs.dates,
        "formula_version": "rotation_v2_unified",
    }


def load_mapping(path: Path) -> dict[str, str]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["mapping"]


def build_rotation(connector: EastmoneyConnector, mapping: dict[str, str], batch_size: int = 5) -> tuple[list[dict], list[str]]:
    source_names = list(dict.fromkeys(mapping.values()))
    found: dict[str, IndustryObservation] = {}
    warnings: list[str] = []
    for start in range(0, len(source_names), batch_size):
        batch = source_names[start:start + batch_size]
        query = f"查询{'、'.join(batch)}板块最新涨跌幅、成交额、主力净流入"
        try:
            response = connector.finance_data(query)
            for obs in parse_industry_tables(response):
                found[obs.source_industry] = obs
        except Exception as exc:
            warnings.append(f"行业批次 {batch} 查询失败: {exc}")
    # Free-tier responses may omit one entity from a successful batch. Retry only gaps.
    for source_name in [name for name in source_names if name not in found]:
        try:
            response = connector.finance_data(f"查询{source_name}板块最新涨跌幅、成交额、主力净流入")
            parsed = parse_industry_tables(response)
            if parsed:
                found[source_name] = parsed[0]
        except Exception as exc:
            warnings.append(f"行业 {source_name} 单独重试失败: {exc}")
    rows: list[dict] = []
    missing: list[str] = []
    for industry, proxy in mapping.items():
        observation = found.get(proxy)
        if not observation:
            missing.append(industry)
            continue
        row = score_observation(observation)
        row.update({"industry": industry, "proxy_industry": proxy, "is_proxy": industry != proxy})
        rows.append(row)
    rows.sort(key=lambda x: x["total_score"], reverse=True)
    for rank, row in enumerate(rows, 1):
        row["rank"] = rank
        row["conclusion"] = "超配观察" if row["total_score"] >= 70 else "重点观察" if row["total_score"] >= 58 else "中性" if row["total_score"] >= 45 else "低配/风险"
    warnings.extend(f"缺失行业: {name}" for name in missing)
    return rows, warnings
