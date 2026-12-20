from __future__ import annotations

from advisor.web.research_sessions import snapshot_context, context_prompt, append_question_check
from advisor.web.research_evidence import EVIDENCE_RULES, verify_documents
from advisor.llm.agy_cli import is_keyless_profile

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.llm import LLMClient
from advisor.llm.prompt_renderer import PromptRenderer
from advisor.web.db import ResearchDatabase
from advisor.web.information_collection import snapshot_items_by_key, snapshot_provenance_table


SHANGHAI = ZoneInfo("Asia/Shanghai")
NODE_TEMPLATES = [
    ("upstream", "上游资源/材料"),
    ("midstream", "中游制造/集成"),
    ("downstream", "下游客户/渠道"),
    ("equipment", "设备与工艺"),
    ("material", "关键材料"),
    ("application", "终端应用"),
    ("customer", "核心客户"),
    ("risk", "风险与反证"),
]


class IndustryChainService:
    def __init__(self, project_root: Path, db: ResearchDatabase, secrets, *, client: LLMClient | None = None):
        self.root = project_root
        self.db = db
        self.secrets = secrets
        self.client = client or LLMClient()
        self.prompts = PromptRenderer(project_root / "prompts")

    def _latest_processed(self, pattern: str) -> dict[str, Any]:
        processed = self.root / "data_cache" / "processed"
        candidates = sorted(processed.glob(pattern), key=lambda path: path.stat().st_mtime, reverse=True)
        if not candidates:
            return {"status": "数据缺失"}
        try:
            payload = json.loads(candidates[0].read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"status": "数据缺失", "path": str(candidates[0])}
        payload["_path"] = str(candidates[0])
        return payload

    def _input_snapshot(self, chain_name: str, focus: str) -> dict[str, Any]:
        return {
            "chain_name": chain_name,
            "focus": focus,
            "industry_cache": self._latest_processed("eastmoney_industry_rotation_*.json"),
            "overseas_cache": self._latest_processed("eastmoney_overseas_*.json"),
            "ideas": self.db.latest_context(report_limit=0, idea_limit=20).get("ideas") or [],
        }

    @staticmethod
    def _compact_payload(value: Any, max_chars: int = 8000) -> Any:
        """Trim bloated rawTable/duplicate fields from upstream payloads so LLM context stays focused and fast."""
        def _strip(obj: Any) -> Any:
            if isinstance(obj, dict):
                out = {}
                for k, v in obj.items():
                    if k in {"rawTable", "raw", "requestId", "traceId"} and ("table" in obj or "data" in obj or "dataTableDTOList" in obj):
                        continue
                    out[k] = _strip(v)
                return out
            if isinstance(obj, list):
                return [_strip(x) for x in obj[:30]]
            if isinstance(obj, str) and len(obj) > 1200:
                return obj[:1200] + "…(已截断)"
            return obj

        cleaned = _strip(value)
        raw = json.dumps(cleaned, ensure_ascii=False)
        if len(raw) <= max_chars:
            return cleaned
        return {"truncated": True, "summary_preview": raw[:max_chars] + "…(数据过长已压缩)"}

    def _input_from_sealed_snapshot(self, snapshot: dict[str, Any], chain_name: str, focus: str) -> dict[str, Any]:
        items = snapshot_items_by_key(snapshot)

        def payload(key: str, limit: int = 7000) -> Any:
            item = items.get(key) or {}
            value = item.get("normalized_payload")
            if not isinstance(value, dict):
                return {}
            return self._compact_payload(value, max_chars=limit)

        return {
            "snapshot_id": snapshot["id"],
            "chain_name": chain_name,
            "focus": focus,
            "industry_cache": payload("industry.market", 7000),
            "overseas_cache": payload("industry.overseas_mapping", 5000),
            "constituents": payload("industry.constituents", 7000),
            "reports": payload("industry.reports", 6000),
            "news_and_policy": payload("industry.news_and_policy", 6000),
            "data_gaps": snapshot.get("data_gaps") or [],
            "ideas": self.db.latest_context(report_limit=0, idea_limit=20).get("ideas") or [],
        }

    def generate_from_snapshot(self, data: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
        return self.generate({**data, "_sealed_snapshot": snapshot})

    @staticmethod
    def _premise_table(snapshot: dict[str, Any], generated: datetime) -> str:
        industry = snapshot.get("industry_cache") or {}
        overseas = snapshot.get("overseas_cache") or {}
        return "\n".join([
            "## 分析前提",
            "",
            "| 分析条件 | 当前状态 | 数据日期/截止时间 | 对结论的影响 |",
            "| --- | --- | --- | --- |",
            f"| 行业轮换缓存 | 覆盖率 {float(industry.get('coverage') or 0):.1%} | {industry.get('data_as_of') or industry.get('date') or industry.get('status') or '未标注'} | 用于判断产业链所处市场风格，不足时降级 |",
            f"| 海外映射缓存 | 覆盖率 {float(overseas.get('coverage') or 0):.1%} | {overseas.get('date') or overseas.get('status') or '未标注'} | 用于海外需求和映射，不足时降级 |",
            f"| 用户关注点 | 已纳入 | {generated.isoformat(timespec='minutes')} | 作为待验证假设，不直接当作事实 |",
        ])

    @staticmethod
    def _default_nodes(chain_name: str, focus: str) -> list[dict[str, Any]]:
        return [
            {
                "id": uuid.uuid4().hex,
                "node_type": node_type,
                "node_name": name,
                "description": f"{chain_name}：{name}。关注点：{focus or '未填写'}",
                "related_industries": [],
                "related_stocks": [],
                "key_metrics": {},
                "risk_factors": [],
                "source_list": [],
                "confidence": "low" if node_type == "risk" else "medium",
            }
            for node_type, name in NODE_TEMPLATES
        ]

    def generate(self, data: dict[str, Any]) -> dict[str, Any]:
        chain_name = str(data.get("chain_name") or "").strip()
        if not chain_name:
            raise ValueError("产业链名称不能为空")
        profile_id = str(data.get("profile_id") or "")
        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("模型配置不存在或未启用")
        api_key = None if is_keyless_profile(profile) else self.secrets.get(profile_id)
        if not api_key and not is_keyless_profile(profile) and not getattr(self.client, "supports_mock_fallback", False):
            raise ValueError("该模型尚未保存 API Key")
        focus = str(data.get("focus") or "").strip()
        depth = "unified"
        generated = datetime.now(SHANGHAI)
        sealed_snapshot = data.get("_sealed_snapshot") if isinstance(data.get("_sealed_snapshot"), dict) else None
        snapshot = (
            self._input_from_sealed_snapshot(sealed_snapshot, chain_name, focus)
            if sealed_snapshot else self._input_snapshot(chain_name, focus)
        )
        prompt = self.prompts.render("industry_chain_report", {
            "chain_name": chain_name,
            "date": generated.date().isoformat(),
            "depth": depth,
            "focus": focus or "无",
            "input_snapshot": json.dumps(snapshot, ensure_ascii=False),
        })
        research_context = snapshot_context(sealed_snapshot)
        answer, usage = self.client.complete(
            profile,
            api_key,
            [{"role": "system", "content": EVIDENCE_RULES + "\n" + prompt.text}, {"role": "user", "content": context_prompt(research_context)}],
            module_name="industry_chain_report",
            prompt_version=f"industry_chain_report-{prompt.version}",
            input_summary=f"{chain_name} {focus}"[:500],
            response_format="markdown",
        )
        answer, coverage = append_question_check(answer, research_context)
        title = f"{chain_name}产业链研究 - {generated.strftime('%Y-%m-%d %H:%M')}"
        source_table = snapshot_provenance_table(sealed_snapshot) if sealed_snapshot else ""
        markdown = "\n\n".join(filter(None, [f"# {title}", source_table, self._premise_table(snapshot, generated), answer.strip()]))
        if sealed_snapshot:
            source_list = [{
                "data_type": item.get("data_type"),
                "original_source": item.get("original_source"),
                "fetched_at": item.get("fetched_at"),
                "data_cutoff": item.get("data_cutoff"),
                "status": item.get("status"),
                "is_secondary_calculation": item.get("is_secondary_calculation"),
                "primary_source_verified": item.get("primary_source_verified"),
            } for item in sealed_snapshot.get("items") or []]
        else:
            source_list = [
                {"type": "industry_cache", "path": (snapshot.get("industry_cache") or {}).get("_path")},
                {"type": "overseas_cache", "path": (snapshot.get("overseas_cache") or {}).get("_path")},
            ]
        return self.db.save_industry_chain_report({
            "chain_name": chain_name,
            "report_date": generated.date().isoformat(),
            "report_title": title,
            "report_markdown": markdown,
            "report_json": {"research_session_id": research_context.get("id"), "question_coverage": coverage, "usage": usage, "focus": focus, "depth": depth, "snapshot_id": snapshot.get("snapshot_id")},
            "input_data_snapshot": snapshot,
            "source_list": source_list,
            "nodes": data.get("nodes") or self._default_nodes(chain_name, focus),
            "model_name": str(profile.get("model") or ""),
            "prompt_version": f"industry_chain_report-{prompt.version}",
            "snapshot_id": snapshot.get("snapshot_id"),
        })
