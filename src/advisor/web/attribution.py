from __future__ import annotations

from advisor.web.research_sessions import snapshot_context, context_prompt, append_question_check
from advisor.web.research_evidence import EVIDENCE_RULES, verify_documents
from advisor.llm.agy_cli import is_keyless_profile

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.llm import LLMClient
from advisor.llm.prompt_renderer import PromptRenderer
from advisor.web.db import ResearchDatabase
from advisor.web.stock_deep_dive import normalize_stock_code


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _ratio(value: Any) -> float:
    number = float(value or 0)
    return number / 100 if abs(number) > 1 else number


class AttributionService:
    def __init__(self, project_root: Path, db: ResearchDatabase, secrets, *, client: LLMClient | None = None):
        self.root = project_root
        self.db = db
        self.secrets = secrets
        self.client = client or LLMClient()
        self.prompts = PromptRenderer(project_root / "prompts")

    def save_trade(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = dict(data)
        payload["stock_code"] = normalize_stock_code(str(payload.get("stock_code") or ""))
        payload["stock_name"] = str(payload.get("stock_name") or payload["stock_code"]).strip() or payload["stock_code"]
        payload["trade_date"] = str(payload.get("trade_date") or datetime.now(SHANGHAI).date().isoformat())
        payload["action"] = str(payload.get("action") or "buy")
        payload["price"] = float(payload.get("price") or 0)
        payload["quantity"] = float(payload.get("quantity") or 0)
        payload["amount"] = float(payload.get("amount") or payload["price"] * payload["quantity"])
        return self.db.save_trade_record(payload)

    @staticmethod
    def _metrics(trade: dict[str, Any], current_price: float, benchmark_return: float, industry_return: float) -> dict[str, float]:
        cost_basis = float(trade.get("price") or 0) * float(trade.get("quantity") or 0)
        total_cost = cost_basis + float(trade.get("fee") or 0) + float(trade.get("tax") or 0) + float(trade.get("commission") or 0) + float(trade.get("transfer_fee") or 0)
        market_value = current_price * float(trade.get("quantity") or 0)
        unrealized_pnl = market_value - total_cost
        pnl_pct = unrealized_pnl / total_cost if total_cost else 0.0
        return {
            "current_price": current_price,
            "unrealized_pnl": round(unrealized_pnl, 4),
            "pnl_pct": pnl_pct,
            "benchmark_return": benchmark_return,
            "industry_return": industry_return,
            "excess_return_vs_benchmark": pnl_pct - benchmark_return,
            "excess_return_vs_industry": pnl_pct - industry_return,
            "attribution_market_beta": benchmark_return,
            "attribution_industry_beta": industry_return - benchmark_return,
            "attribution_stock_alpha": pnl_pct - industry_return,
        }

    def generate_review(self, data: dict[str, Any]) -> dict[str, Any]:
        trade_id = str(data.get("trade_id") or data.get("trade_record_id") or "")
        trade = self.db.get_trade_record(trade_id)
        if not trade:
            raise ValueError("交易记录不存在")
        profile_id = str(data.get("profile_id") or "")
        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("模型配置不存在或未启用")
        api_key = None if is_keyless_profile(profile) else self.secrets.get(profile_id)
        if not api_key and not is_keyless_profile(profile) and not getattr(self.client, "supports_mock_fallback", False):
            raise ValueError("该模型尚未保存 API Key")
        current_price = float(data.get("current_price") or trade.get("price") or 0)
        benchmark_return = _ratio(data.get("benchmark_return"))
        industry_return = _ratio(data.get("industry_return"))
        metrics = self._metrics(trade, current_price, benchmark_return, industry_return)
        prompt = self.prompts.render("trade_attribution_review", {
            "pre_trade_plan": json.dumps({"trade_reason": trade.get("trade_reason"), "thesis": trade.get("thesis")}, ensure_ascii=False),
            "trade_records": json.dumps(trade, ensure_ascii=False),
            "price_path": json.dumps({"current_price": current_price}, ensure_ascii=False),
            "metrics": json.dumps(metrics, ensure_ascii=False),
        })
        answer, usage = self.client.complete(
            profile,
            api_key,
            [{"role": "system", "content": prompt.text}],
            module_name="trade_attribution",
            prompt_version=f"trade_attribution_review-{prompt.version}",
            input_summary=f"{trade.get('stock_name')} {trade.get('stock_code')}"[:500],
            response_format="markdown",
        )
        review = {
            "trade_record_id": trade_id,
            "review_date": datetime.now(SHANGHAI).date().isoformat(),
            "current_price": current_price,
            "realized_pnl": None,
            "unrealized_pnl": metrics["unrealized_pnl"],
            "pnl_pct": metrics["pnl_pct"],
            "holding_days": None,
            "max_favorable_excursion": None,
            "max_adverse_excursion": None,
            "benchmark_return": benchmark_return,
            "industry_return": industry_return,
            "excess_return_vs_benchmark": metrics["excess_return_vs_benchmark"],
            "excess_return_vs_industry": metrics["excess_return_vs_industry"],
            "attribution_market_beta": metrics["attribution_market_beta"],
            "attribution_industry_beta": metrics["attribution_industry_beta"],
            "attribution_stock_alpha": metrics["attribution_stock_alpha"],
            "attribution_position_sizing": None,
            "attribution_timing": 0.0 if data.get("plan_followed") else None,
            "attribution_luck_or_unclassified": None,
            "plan_followed": data.get("plan_followed"),
            "violated_rules": data.get("violated_rules") or [],
            "review_conclusion": answer.strip(),
            "next_action_suggestion": data.get("next_action_suggestion"),
            "benchmark_comparison_json": {"usage": usage},
            "industry_comparison_json": {"metrics": metrics},
        }
        return self.db.save_trade_attribution(review)
