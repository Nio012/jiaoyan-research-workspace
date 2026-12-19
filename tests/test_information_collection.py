from __future__ import annotations

import pytest

from advisor.web.db import ResearchDatabase
from advisor.web.information_collection import AStockDataProvider, EastmoneyResearchProvider, InformationCollectionService, RecipeRegistry
from advisor.web.research_runs import ResearchRunOrchestrator


def test_snapshot_repository_seals_items_and_rejects_late_mutation(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    run = db.create_research_run(
        module="stock",
        subject={"stock_code": "300308.SZ", "stock_name": "中际旭创"},
        request_payload={"research_mode": "standard"},
        profile_id="deepseek",
        model_name="deepseek-chat",
    )
    snapshot = db.create_data_snapshot(
        run_id=run["id"],
        module="stock",
        subject=run["subject"],
        analysis_cutoff="2026-07-06T09:00:00+08:00",
    )
    item = db.save_snapshot_item(snapshot["id"], {
        "requirement_key": "stock.quote.300308",
        "data_type": "实时行情",
        "entity_type": "stock",
        "entity_id": "300308.SZ",
        "provider": "a_stock_data",
        "original_source": "腾讯财经",
        "request_parameters": {"code": "300308"},
        "fetched_at": "2026-07-06T09:00:01+08:00",
        "data_cutoff": "2026-07-06T09:00:01+08:00",
        "status": "loaded",
        "is_secondary_calculation": False,
        "primary_source_verified": "不适用",
        "normalized_payload": {"price": 100.5},
    })

    assert item["normalized_payload"]["price"] == 100.5
    sealed = db.seal_data_snapshot(snapshot["id"])
    assert sealed["status"] == "sealed"
    assert sealed["item_count"] == 1
    assert sealed["loaded_count"] == 1
    assert sealed["items"][0]["original_source"] == "腾讯财经"

    with pytest.raises(ValueError, match="已封存"):
        db.save_snapshot_item(snapshot["id"], {
            "requirement_key": "stock.quote.300308.retry",
            "data_type": "实时行情",
            "entity_type": "stock",
            "entity_id": "300308.SZ",
            "provider": "a_stock_data",
            "original_source": "腾讯财经",
            "status": "loaded",
            "normalized_payload": {"price": 101.0},
        })


def test_recipes_cover_stock_industry_and_premarket():
    registry = RecipeRegistry()

    assert {item.requirement_key for item in registry.build("stock", {"stock_code": "300308.SZ"}, "standard")} == {
        "stock.market_and_valuation",
        "stock.financial_statements",
        "stock.company_and_f10",
        "stock.announcements",
        "stock.research_and_expectations",
        "stock.market_signals",
        "stock.risk_and_capital",
    }
    assert {item.requirement_key for item in registry.build("industry", {"chain_name": "光模块"}, "standard")} == {
        "industry.market",
        "industry.constituents",
        "industry.reports",
        "industry.news_and_policy",
        "industry.overseas_mapping",
    }
    assert {item.requirement_key for item in registry.build("premarket", {"target_date": "2026-07-07"}, "standard")} == {
        "premarket.indexes",
        "premarket.industry_rotation",
        "premarket.overseas",
        "premarket.geopolitics",
    }


class RecordingProvider:
    def __init__(self, failing_key: str = ""):
        self.calls = []
        self.failing_key = failing_key

    def fetch(self, requirement, *, subject, mode, focus):
        self.calls.append(requirement.requirement_key)
        if requirement.requirement_key == self.failing_key:
            raise RuntimeError("source unavailable")
        return {
            "status": "loaded",
            "original_source": f"source:{requirement.requirement_key}",
            "fetched_at": "2026-07-06T10:00:00+08:00",
            "data_cutoff": "2026-07-06T10:00:00+08:00",
            "primary_source_verified": "不适用",
            "payload": {"key": requirement.requirement_key, "subject": subject},
        }


def test_collection_is_fresh_per_run_and_non_blocking_on_item_failure(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    provider = RecordingProvider(failing_key="stock.market_signals")
    service = InformationCollectionService(db, providers={"a_stock_data": provider})

    snapshots = []
    for _ in range(2):
        run = db.create_research_run(
            module="stock",
            subject={"stock_code": "300308.SZ"},
            request_payload={"research_mode": "standard"},
        )
        snapshots.append(service.collect(
            run_id=run["id"],
            module="stock",
            subject=run["subject"],
            mode="standard",
            focus="CPO",
            analysis_cutoff="2026-07-06T10:00:00+08:00",
        ))

    assert snapshots[0]["id"] != snapshots[1]["id"]
    assert len(provider.calls) == 14
    assert snapshots[0]["status"] == "sealed"
    assert snapshots[0]["item_count"] == 7
    assert snapshots[0]["loaded_count"] == 6
    failed = next(item for item in snapshots[0]["items"] if item["requirement_key"] == "stock.market_signals")
    assert failed["status"] == "error"
    assert failed["error_message"] == "source unavailable"
    assert snapshots[0]["data_gaps"][0]["data_type"] == "题材、资金流与龙虎榜"


def test_orchestrator_analyzes_only_after_snapshot_is_sealed(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    provider = RecordingProvider()
    collector = InformationCollectionService(db, providers={"a_stock_data": provider})
    orchestrator = ResearchRunOrchestrator(db, collector)
    observed = {}

    def analyze(request, snapshot):
        observed["snapshot_status"] = snapshot["status"]
        observed["snapshot_id"] = snapshot["id"]
        observed["item_count"] = len(snapshot["items"])
        return {"id": "report-123", "report_markdown": "# report"}

    result = orchestrator.execute(
        module="stock",
        subject={"stock_code": "300308.SZ"},
        request_payload={"research_mode": "standard", "focus": "CPO"},
        profile_id="deepseek",
        model_name="deepseek-chat",
        analysis_callback=analyze,
        analysis_cutoff="2026-07-06T10:00:00+08:00",
    )

    assert observed == {
        "snapshot_status": "sealed",
        "snapshot_id": result["snapshot_id"],
        "item_count": 7,
    }
    assert result["status"] == "completed"
    assert result["stage"] == "completed"
    assert result["report_id"] == "report-123"


def test_orchestrator_preserves_snapshot_when_analysis_fails(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    collector = InformationCollectionService(db, providers={"a_stock_data": RecordingProvider()})
    orchestrator = ResearchRunOrchestrator(db, collector)

    def fail_analysis(request, snapshot):
        raise RuntimeError("model failed")

    run = orchestrator.execute(
        module="stock",
        subject={"stock_code": "300308.SZ"},
        request_payload={"research_mode": "standard"},
        analysis_callback=fail_analysis,
    )

    assert run["status"] == "failed"
    assert run["stage"] == "analysis_failed"
    assert run["error_message"] == "model failed"
    assert db.get_data_snapshot(run["snapshot_id"])["status"] == "sealed"


def test_orchestrator_preserves_visible_analysis_stage_when_analysis_fails(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    collector = InformationCollectionService(db, providers={"a_stock_data": RecordingProvider()})
    orchestrator = ResearchRunOrchestrator(db, collector)

    def fail_during_final_analysis(request, snapshot):
        db.update_research_run(
            request["_run_id"],
            stage="analyzing_final",
            progress_total=3,
            progress_completed=2,
        )
        raise RuntimeError("read timeout")

    run = orchestrator.execute(
        module="stock",
        subject={"stock_code": "300308.SZ"},
        request_payload={"research_mode": "standard"},
        analysis_callback=fail_during_final_analysis,
    )

    assert run["status"] == "failed"
    assert run["stage"] == "analyzing_final"
    assert run["progress_total"] == 3
    assert run["progress_completed"] == 2
    assert run["error_message"] == "read timeout"


def test_orchestrator_can_execute_a_precreated_queued_run(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    collector = InformationCollectionService(db, providers={"a_stock_data": RecordingProvider()})
    orchestrator = ResearchRunOrchestrator(db, collector)
    queued = db.create_research_run(
        module="stock",
        subject={"stock_code": "300308.SZ"},
        request_payload={"research_mode": "standard"},
    )

    completed = orchestrator.execute(
        run_id=queued["id"],
        module="stock",
        subject=queued["subject"],
        request_payload=queued["request"],
        analysis_callback=lambda request, snapshot: {"id": "report-existing"},
    )

    assert completed["id"] == queued["id"]
    assert completed["status"] == "completed"
    assert len(db.list_research_runs()) == 1


def test_a_stock_provider_fetches_bundle_once_and_splits_snapshot_items(tmp_path):
    class BundleConnector:
        def __init__(self):
            self.calls = []

        def fetch_stock_bundle(self, code, name, mode):
            self.calls.append((code, name, mode))
            return {
                "status": "loaded",
                "fetched_at": "2026-07-06T10:00:00+08:00",
                "market": {"quote": {"status": "loaded", "data": {"price": 100}}},
                "financial": {"income": {"status": "loaded", "data": [{"revenue": 10}]}},
                "business": {"f10": {"status": "loaded", "data": {"summary": "CPO"}}},
                "announcements": {"cninfo": {"status": "loaded", "data": [{"title": "年报"}]}},
                "research_and_expectations": {"reports": []},
                "market_signals": {"fund_flow": []},
                "risk_and_capital": {"lockup": []},
                "data_gaps": [],
            }

    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    connector = BundleConnector()
    provider = AStockDataProvider(connector)
    service = InformationCollectionService(db, providers={"a_stock_data": provider})
    run = db.create_research_run(
        module="stock",
        subject={"stock_code": "300308.SZ", "stock_name": "中际旭创"},
        request_payload={"research_mode": "standard"},
    )

    snapshot = service.collect(
        run_id=run["id"], module="stock", subject=run["subject"], mode="standard", focus="CPO"
    )

    assert connector.calls == [("300308.SZ", "中际旭创", "standard")]
    items = {item["requirement_key"]: item for item in snapshot["items"]}
    assert items["stock.market_and_valuation"]["normalized_payload"]["quote"]["data"]["price"] == 100
    assert items["stock.financial_statements"]["normalized_payload"]["income"]["data"][0]["revenue"] == 10
    assert snapshot["loaded_count"] == 7


def test_a_stock_provider_preserves_partial_child_failures_as_snapshot_gaps(tmp_path):
    class PartialBundleConnector:
        def fetch_stock_bundle(self, code, name, mode):
            loaded = {"status": "loaded", "data": {"value": 1}, "error": ""}
            return {
                "fetched_at": "2026-07-06T10:00:00+08:00",
                "market": {"quote": loaded},
                "financial": {"income": loaded},
                "business": {"f10": loaded},
                "announcements": {"cninfo": loaded},
                "research_and_expectations": {
                    "reports": loaded,
                    "consensus": {"status": "error", "data": None, "error": "THS unavailable"},
                },
                "market_signals": {
                    "fund_flow": {"status": "error", "data": None, "error": "flow unavailable"},
                },
                "risk_and_capital": {
                    "lockup": {"status": "missing", "data": [], "error": "no records"},
                },
            }

    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    provider = AStockDataProvider(PartialBundleConnector())
    service = InformationCollectionService(db, providers={"a_stock_data": provider})
    run = db.create_research_run(module="stock", subject={"stock_code": "300308.SZ"}, request_payload={})

    snapshot = service.collect(
        run_id=run["id"], module="stock", subject=run["subject"], mode="standard", focus=""
    )

    items = {item["requirement_key"]: item for item in snapshot["items"]}
    partial = items["stock.research_and_expectations"]
    failed = items["stock.market_signals"]
    assert partial["status"] == "loaded"
    assert partial["validation_warnings"] == ["consensus：THS unavailable"]
    assert failed["status"] == "error"
    assert failed["error_message"] == "fund_flow：flow unavailable"
    assert any(gap["requirement_key"] == "stock.research_and_expectations" and gap["status"] == "partial" for gap in snapshot["data_gaps"])
    assert snapshot["loaded_count"] == 4


def test_a_stock_provider_turns_bundle_failure_into_seven_data_gaps(tmp_path):
    class FailingConnector:
        def __init__(self):
            self.calls = 0

        def fetch_stock_bundle(self, code, name, mode):
            self.calls += 1
            raise RuntimeError("upstream unavailable")

    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    connector = FailingConnector()
    service = InformationCollectionService(db, providers={"a_stock_data": AStockDataProvider(connector)})
    run = db.create_research_run(module="stock", subject={"stock_code": "300308.SZ"}, request_payload={})

    snapshot = service.collect(
        run_id=run["id"], module="stock", subject=run["subject"], mode="standard", focus=""
    )

    assert snapshot["status"] == "sealed"
    assert snapshot["loaded_count"] == 0
    assert len(snapshot["data_gaps"]) == 7
    assert all(item["error_message"] == "upstream unavailable" for item in snapshot["items"])
    assert connector.calls == 1


def test_eastmoney_provider_collects_all_55_industries_in_eleven_fresh_batches(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    mapping = "mapping:\n" + "\n".join(f"  行业{i}: 代理{i}" for i in range(55))
    (config / "eastmoney_industry_mapping.yaml").write_text(mapping, encoding="utf-8")
    (config / "overseas_pool.yaml").write_text("groups:\n  指数: [纳斯达克]", encoding="utf-8")

    class FakeEastmoney:
        def __init__(self):
            self.queries = []

        def finance_data(self, query):
            self.queries.append(query)
            return {"data": {"searchDataResultDTO": {"dataTableDTOList": []}}}

        def search_news(self, query):
            return {"news": []}

    connector = FakeEastmoney()
    provider = EastmoneyResearchProvider(tmp_path, connector)
    requirement = next(
        item for item in RecipeRegistry().build("premarket", {"target_date": "2026-07-07"}, "standard")
        if item.requirement_key == "premarket.industry_rotation"
    )

    result = provider.fetch(requirement, subject={"target_date": "2026-07-07"}, mode="standard", focus="")

    assert len(connector.queries) == 11
    assert result["payload"]["requested"] == 55
    assert result["payload"]["total_batches"] == 11
    assert result["status"] == "missing"
