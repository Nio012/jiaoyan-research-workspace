from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from advisor.analysis.eastmoney_rotation import load_mapping, parse_industry_tables, score_observation
from advisor.web.db import ResearchDatabase
from advisor.web.jobs import A_SHARE_INDEXES, DataJobManager


SHANGHAI = ZoneInfo("Asia/Shanghai")


def snapshot_items_by_key(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if snapshot.get("status") != "sealed":
        raise ValueError("分析只能读取已封存的数据快照")
    return {str(item.get("requirement_key")): item for item in snapshot.get("items") or []}


def snapshot_provenance_table(snapshot: dict[str, Any]) -> str:
    """Render source metadata deterministically before any model-authored content."""
    items = snapshot_items_by_key(snapshot)

    def cell(value: Any) -> str:
        return str(value if value not in (None, "") else "未标注").replace("|", "｜").replace("\n", " ")

    rows = []
    for key in sorted(items):
        item = items[key]
        status = cell(item.get("status"))
        if item.get("error_message"):
            status = f"{status}：{cell(item['error_message'])}"
        if item.get("validation_warnings"):
            status += "；" + cell("；".join(item["validation_warnings"]))
        rows.append(
            "| " + " | ".join([
                cell(item.get("data_type")),
                cell(item.get("original_source")),
                cell(item.get("fetched_at")),
                cell(item.get("data_cutoff")),
                status,
                "是" if item.get("is_secondary_calculation") else "否",
                cell(item.get("primary_source_verified")),
            ]) + " |"
        )
    return "\n".join([
        "## 数据快照与来源",
        "",
        f"快照编号：`{snapshot.get('id') or '未标注'}`",
        f"分析截止：{snapshot.get('analysis_cutoff') or '未标注'}｜完整度：{float(snapshot.get('completeness') or 0):.1%}",
        "",
        "| 数据类型 | 原始数据源 | 获取时间 | 数据截止日 | 状态 | 是否二次计算 | 是否经一级来源核验 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        *rows,
    ])


@dataclass(frozen=True)
class DataRequirement:
    requirement_key: str
    data_type: str
    provider: str
    entity_type: str
    operation: str
    parameters: dict[str, Any] = field(default_factory=dict)


class RecipeRegistry:
    _RECIPES = {
        "stock": (
            ("stock.market_and_valuation", "行情与估值", "a_stock_data", "market_and_valuation"),
            ("stock.financial_statements", "财务报表与财务快照", "a_stock_data", "financial_statements"),
            ("stock.company_and_f10", "公司资料与F10", "a_stock_data", "company_and_f10"),
            ("stock.announcements", "公司公告与定期报告", "a_stock_data", "announcements"),
            ("stock.research_and_expectations", "研报与一致预期", "a_stock_data", "research_and_expectations"),
            ("stock.market_signals", "题材、资金流与龙虎榜", "a_stock_data", "market_signals"),
            ("stock.risk_and_capital", "解禁、两融、大宗、股东与分红", "a_stock_data", "risk_and_capital"),
        ),
        "industry": (
            ("industry.market", "行业行情、宽度与资金", "eastmoney_research", "industry_market"),
            ("industry.constituents", "行业成分与龙头公司", "eastmoney_research", "industry_constituents"),
            ("industry.reports", "行业研报", "eastmoney_research", "industry_reports"),
            ("industry.news_and_policy", "行业新闻与政策", "eastmoney_research", "industry_news"),
            ("industry.overseas_mapping", "行业海外映射", "eastmoney_research", "industry_overseas"),
        ),
        "premarket": (
            ("premarket.indexes", "A股六大指数", "eastmoney_research", "premarket_indexes"),
            ("premarket.industry_rotation", "55行业轮换", "eastmoney_research", "premarket_industry"),
            ("premarket.overseas", "海外市场映射", "eastmoney_research", "premarket_overseas"),
            ("premarket.geopolitics", "国际政治与政策新闻", "eastmoney_research", "premarket_geopolitics"),
        ),
    }

    def build(self, module: str, subject: dict[str, Any], mode: str) -> tuple[DataRequirement, ...]:
        if module not in self._RECIPES:
            raise ValueError("研究模块仅支持 stock、industry 或 premarket")
        entity_id = str(
            subject.get("stock_code") or subject.get("chain_name") or subject.get("target_date") or "market"
        )
        return tuple(
            DataRequirement(
                requirement_key=key,
                data_type=data_type,
                provider=provider,
                entity_type=module,
                operation=operation,
                parameters={"entity_id": entity_id, "mode": mode},
            )
            for key, data_type, provider, operation in self._RECIPES[module]
        )


class AStockDataProvider:
    _SECTIONS = {
        "market_and_valuation": ("market", "腾讯财经、通达信、东方财富"),
        "financial_statements": ("financial", "新浪财经、通达信/mootdx"),
        "company_and_f10": ("business", "东方财富、通达信/mootdx"),
        "announcements": ("announcements", "巨潮资讯"),
        "research_and_expectations": ("research_and_expectations", "东方财富、同花顺"),
        "market_signals": ("market_signals", "东方财富、同花顺"),
        "risk_and_capital": ("risk_and_capital", "东方财富"),
    }

    def __init__(self, connector: Any):
        self.connector = connector
        self._bundle: dict[str, Any] | None = None
        self._error = ""
        self._started = False

    def start_run(self, *, subject: dict[str, Any], mode: str, focus: str) -> None:
        code = str(subject.get("stock_code") or "")
        name = str(subject.get("stock_name") or code)
        self._bundle = None
        self._error = ""
        self._started = True
        try:
            self._bundle = self.connector.fetch_stock_bundle(code, name, mode)
        except Exception as exc:
            self._error = str(exc)

    def fetch(self, requirement: DataRequirement, *, subject: dict[str, Any], mode: str, focus: str) -> dict[str, Any]:
        if not self._started:
            self.start_run(subject=subject, mode=mode, focus=focus)
        section, source = self._SECTIONS[requirement.operation]
        if self._error:
            return {
                "status": "error",
                "original_source": source,
                "primary_source_verified": "否",
                "payload": {},
                "error_message": self._error,
            }
        payload = (self._bundle or {}).get(section)
        children = payload if isinstance(payload, dict) else {}
        child_results = {
            str(name): value for name, value in children.items()
            if isinstance(value, dict) and value.get("status") in {"loaded", "missing", "error", "invalid"}
        }
        loaded_children = [name for name, value in child_results.items() if value.get("status") == "loaded"]
        failed_children = [
            f"{name}：{value.get('error') or value.get('status') or '数据缺失'}"
            for name, value in child_results.items() if value.get("status") != "loaded"
        ]
        if payload in (None, {}, []):
            status = "missing"
            error = f"a-stock-data 未返回 {requirement.data_type}"
        elif child_results and not loaded_children:
            status = "error" if any(value.get("status") == "error" for value in child_results.values()) else "missing"
            error = "；".join(failed_children)
        else:
            status = "loaded"
            error = ""
        return {
            "status": status,
            "original_source": source,
            "fetched_at": str((self._bundle or {}).get("fetched_at") or ""),
            "data_cutoff": str((self._bundle or {}).get("fetched_at") or ""),
            "primary_source_verified": "否" if section != "market" else "不适用",
            "payload": payload or {},
            "error_message": error,
            "validation_warnings": failed_children if status == "loaded" else [],
        }


class EastmoneyResearchProvider:
    """Fresh, per-run Eastmoney collector for industry and premarket recipes."""

    def __init__(self, project_root: Any, connector: Any):
        self.root = project_root
        self.connector = connector
        self.jobs = DataJobManager(project_root, None, None)

    @staticmethod
    def _tables(response: dict[str, Any]) -> list[dict[str, Any]]:
        return (((response.get("data") or {}).get("searchDataResultDTO") or {}).get("dataTableDTOList") or [])

    @staticmethod
    def _result(payload: dict[str, Any], *, source: str, has_data: bool, verified: str = "不适用") -> dict[str, Any]:
        now = datetime.now(SHANGHAI).isoformat(timespec="seconds")
        return {
            "status": "loaded" if has_data else "missing",
            "original_source": source,
            "fetched_at": now,
            "data_cutoff": str(payload.get("data_as_of") or payload.get("date") or now),
            "primary_source_verified": verified,
            "payload": payload,
            "error_message": "" if has_data else "本次接口返回可用记录为空",
        }

    def _premarket_indexes(self) -> dict[str, Any]:
        batch = self.jobs._fetch_indexes_batch(self.connector)
        indexes = ((batch.get("response") or {}).get("indexes") or [])
        names = {str(item.get("name")) for item in indexes}
        dates = [str(item.get("trade_date")) for item in indexes if item.get("trade_date")]
        return {
            "date": datetime.now(SHANGHAI).date().isoformat(),
            "data_as_of": max(dates) if dates else None,
            "coverage": len(names) / len(A_SHARE_INDEXES),
            "indexes": indexes,
            "missing": [name for name in A_SHARE_INDEXES if name not in names],
            "requested": len(A_SHARE_INDEXES),
            "total_batches": 1,
            "raw": batch,
        }

    def _premarket_industry(self) -> dict[str, Any]:
        mapping = load_mapping(self.root / "config" / "eastmoney_industry_mapping.yaml")
        batches = [self.jobs._fetch_batch(self.connector, "industry", index) for index in range(11)]
        found = {}
        for batch in batches:
            for observation in parse_industry_tables(batch.get("response") or {}):
                found[observation.source_industry] = observation
        rows, missing = [], []
        for industry, proxy in mapping.items():
            observation = found.get(proxy)
            if observation is None:
                missing.append({"industry": industry, "proxy_industry": proxy})
                continue
            row = score_observation(observation)
            row.update({"industry": industry, "proxy_industry": proxy, "is_proxy": industry != proxy})
            rows.append(row)
        rows.sort(key=lambda item: item["total_score"], reverse=True)
        for rank, row in enumerate(rows, 1):
            row["rank"] = rank
        return {
            "date": datetime.now(SHANGHAI).date().isoformat(),
            "data_as_of": next((row.get("dates", [None])[0] for row in rows if row.get("dates")), None),
            "coverage": len(rows) / len(mapping) if mapping else 0,
            "ranking": rows,
            "missing": missing,
            "requested": len(mapping),
            "total_batches": 11,
            "raw_batches": batches,
        }

    def _premarket_overseas(self) -> dict[str, Any]:
        batches = [self.jobs._fetch_batch(self.connector, "overseas", index) for index in range(6)]
        items = []
        requested = 0
        for batch in batches:
            requested += len(batch.get("requested") or [])
            for table_item in self._tables(batch.get("response") or {}):
                table = table_item.get("table") or {}
                name_map = {str(value): str(key) for key, value in (table_item.get("nameMap") or {}).items()}
                items.append({
                    "entity": table_item.get("entityName"),
                    "dates": table.get("headName") or [],
                    "changes": table.get(name_map.get("涨跌幅", ""), []),
                    "closes": table.get(name_map.get("收盘价", ""), []),
                })
        return {
            "date": datetime.now(SHANGHAI).date().isoformat(),
            "coverage": len(items) / requested if requested else 0,
            "requested": requested,
            "returned": len(items),
            "items": items,
            "total_batches": 6,
            "raw_batches": batches,
        }

    def fetch(self, requirement: DataRequirement, *, subject: dict[str, Any], mode: str, focus: str) -> dict[str, Any]:
        operation = requirement.operation
        chain = str(subject.get("chain_name") or focus or "目标行业")
        if operation == "industry_market":
            query = f"查询{chain}行业最新涨跌幅、成交额、主力净流入、近20日表现和估值"
            payload = {"query": query, "response": self.connector.finance_data(query)}
            return self._result(payload, source="东方财富行业行情", has_data=bool(payload["response"]))
        if operation == "industry_constituents":
            query = f"查询{chain}产业链A股核心公司、总市值、营收增速、净利润增速和市盈率"
            payload = {"query": query, "response": self.connector.finance_data(query)}
            return self._result(payload, source="东方财富公司与财务数据", has_data=bool(payload["response"]), verified="否")
        if operation == "industry_reports":
            query = f"检索最近90天{chain}行业研报、公司研报和机构观点"
            payload = {"query": query, "response": self.connector.search_news(query)}
            return self._result(payload, source="东方财富研报与资讯", has_data=bool(payload["response"]), verified="否")
        if operation == "industry_news":
            query = f"检索最近30天{chain}产业政策、订单、价格、技术迭代和供需相关新闻"
            payload = {"query": query, "response": self.connector.search_news(query)}
            return self._result(payload, source="东方财富新闻", has_data=bool(payload["response"]), verified="否")
        if operation == "industry_overseas":
            query = f"查询与{chain}相关的美股、港股和全球行业指数最新收盘价、涨跌幅及关键经营数据"
            payload = {"query": query, "response": self.connector.finance_data(query)}
            return self._result(payload, source="东方财富全球行情", has_data=bool(payload["response"]))
        if operation == "premarket_indexes":
            payload = self._premarket_indexes()
            return self._result(payload, source="东方财富六大A股指数", has_data=bool(payload["indexes"]))
        if operation == "premarket_industry":
            payload = self._premarket_industry()
            return self._result(payload, source="东方财富55行业分批查询", has_data=bool(payload["ranking"]))
        if operation == "premarket_overseas":
            payload = self._premarket_overseas()
            return self._result(payload, source="东方财富全球行情分批查询", has_data=bool(payload["items"]))
        if operation == "premarket_geopolitics":
            batch = self.jobs._fetch_batch(self.connector, "geopolitics", 0)
            payload = {
                "date": datetime.now(SHANGHAI).date().isoformat(),
                "query": batch.get("query"),
                "response": batch.get("response") or {},
                "total_batches": 1,
            }
            return self._result(payload, source="东方财富国际新闻", has_data=bool(payload["response"]), verified="否")
        raise ValueError(f"不支持的东方财富采集操作：{operation}")


class InformationCollectionService:
    def __init__(
        self,
        db: ResearchDatabase,
        *,
        providers: dict[str, Any],
        recipes: RecipeRegistry | None = None,
    ):
        self.db = db
        self.providers = providers
        self.recipes = recipes or RecipeRegistry()

    def collect(
        self,
        *,
        run_id: str,
        module: str,
        subject: dict[str, Any],
        mode: str,
        focus: str,
        analysis_cutoff: str = "",
        context_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        requirements = self.recipes.build(module, subject, mode)
        cutoff = analysis_cutoff or datetime.now(SHANGHAI).isoformat(timespec="seconds")
        snapshot = self.db.create_data_snapshot(
            run_id=run_id,
            module=module,
            subject=subject,
            analysis_cutoff=cutoff,
        )
        self.db.update_research_run(
            run_id,
            status="running",
            stage="collecting",
            progress_total=len(requirements),
            progress_completed=0,
            snapshot_id=snapshot["id"],
        )
        # Capture local evidence and questions before external providers run.
        for item in context_items or []:
            self.db.save_snapshot_item(snapshot["id"], {
                "entity_type": module, "entity_id": str(subject.get("stock_code") or subject.get("chain_name") or subject.get("target_date") or "market"),
                "provider": "local_research", "original_source": "用户问题与本地材料",
                "status": "loaded", "primary_source_verified": "不适用", "fetched_at": cutoff,
                "data_cutoff": cutoff, **item,
            })
        started: set[int] = set()
        for provider in self.providers.values():
            identity = id(provider)
            if identity in started:
                continue
            started.add(identity)
            hook = getattr(provider, "start_run", None)
            if callable(hook):
                hook(subject=subject, mode=mode, focus=focus)

        completed = 0
        for requirement in requirements:
            provider = self.providers.get(requirement.provider)
            now = datetime.now(SHANGHAI).isoformat(timespec="seconds")
            if provider is None:
                result = {
                    "status": "error",
                    "original_source": requirement.provider,
                    "error_message": f"数据 Provider 未配置：{requirement.provider}",
                    "payload": {},
                }
            else:
                try:
                    result = provider.fetch(requirement, subject=subject, mode=mode, focus=focus)
                except Exception as exc:
                    result = {
                        "status": "error",
                        "original_source": requirement.provider,
                        "error_message": str(exc),
                        "payload": {},
                    }
            payload = result.get("payload")
            status = str(result.get("status") or ("loaded" if payload not in (None, {}, []) else "missing"))
            if status == "loaded" and payload in (None, {}, []):
                status = "missing"
            self.db.save_snapshot_item(snapshot["id"], {
                "requirement_key": requirement.requirement_key,
                "data_type": requirement.data_type,
                "entity_type": requirement.entity_type,
                "entity_id": requirement.parameters["entity_id"],
                "provider": requirement.provider,
                "original_source": str(result.get("original_source") or requirement.provider),
                "request_parameters": requirement.parameters,
                "fetched_at": str(result.get("fetched_at") or now),
                "data_cutoff": str(result.get("data_cutoff") or result.get("fetched_at") or now),
                "status": status,
                "is_secondary_calculation": bool(result.get("is_secondary_calculation")),
                "calculation_method": str(result.get("calculation_method") or ""),
                "primary_source_verified": str(result.get("primary_source_verified") or "否"),
                "validation_warnings": result.get("validation_warnings") or [],
                "error_message": str(result.get("error_message") or result.get("error") or ""),
                "raw_payload_path": str(result.get("raw_payload_path") or ""),
                "raw_hash": str(result.get("raw_hash") or ""),
                "normalized_payload": payload,
            })
            completed += 1
            self.db.update_research_run(run_id, progress_completed=completed)

        self.db.update_research_run(run_id, stage="validating")
        sealed = self.db.seal_data_snapshot(snapshot["id"])
        self.db.update_research_run(run_id, stage="snapshot_ready")
        return sealed
