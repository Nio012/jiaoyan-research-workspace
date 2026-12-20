from __future__ import annotations

import json
from pathlib import Path

from advisor.web.attribution import AttributionService
from advisor.web.db import ResearchDatabase
from advisor.web.industry_chain import IndustryChainService
from advisor.web.secrets import MemorySecretStore


class FakeLLM:
    supports_mock_fallback = True

    def __init__(self):
        self.calls = []

    def complete(self, profile, api_key, messages, **kwargs):
        self.calls.append({"profile": profile, "messages": messages, "kwargs": kwargs})
        if kwargs["module_name"] == "industry_chain_report":
            assert "产业链深度研究" in messages[0]["content"]
            assert "光模块/CPO" in messages[0]["content"]
            return "## 核心结论\n\n光模块/CPO 景气度取决于海外 AI 资本开支和交换机迭代。", {"mode": "fake"}
        if kwargs["module_name"] == "trade_attribution":
            assert "交易归因复盘" in messages[0]["content"]
            assert "中际旭创" in messages[0]["content"]
            return "## 归因结论\n\n收益主要来自个股 alpha，行业 beta 次之。", {"mode": "fake"}
        raise AssertionError(kwargs["module_name"])


def make_root(tmp_path: Path) -> Path:
    root = tmp_path
    (root / "prompts").mkdir()
    (root / "prompts" / "industry_chain_report.md").write_text(
        "<!-- prompt-version: 1.0.0 -->\n# 产业链深度研究\n研究对象：{{chain_name}}\n研究日期：{{date}}\n研究深度：{{depth}}\n关注重点：{{focus}}\n输入资料：{{input_snapshot}}",
        encoding="utf-8",
    )
    (root / "prompts" / "trade_attribution_review.md").write_text(
        "<!-- prompt-version: 1.0.0 -->\n# 交易归因复盘\n事前计划：{{pre_trade_plan}}\n交易记录：{{trade_records}}\n价格路径与基准：{{price_path}}\n统计指标：{{metrics}}",
        encoding="utf-8",
    )
    processed = root / "data_cache" / "processed"
    processed.mkdir(parents=True)
    (processed / "eastmoney_industry_rotation_2026-06-23.json").write_text(
        json.dumps({"date": "2026-06-23", "coverage": 0.9, "ranking": [{"industry": "通信设备", "rank": 3}]}),
        encoding="utf-8",
    )
    return root


def make_db(root: Path):
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.save_profile({"id": "model", "name": "研究模型", "provider_type": "mock", "base_url": "https://example.com/v1", "model": "mock-research", "api_style": "openai_chat"})
    secrets = MemorySecretStore()
    return db, secrets


def test_industry_chain_report_generation_saves_report_and_nodes(tmp_path):
    root = make_root(tmp_path)
    db, secrets = make_db(root)
    client = FakeLLM()
    service = IndustryChainService(root, db, secrets, client=client)

    report = service.generate({
        "chain_name": "光模块/CPO",
        "profile_id": "model",
        "focus": "海外AI资本开支、交换机迭代、A股映射",
        "depth": "deep",
    })

    assert report["chain_name"] == "光模块/CPO"
    assert "## 分析前提" in report["report_markdown"]
    assert "光模块/CPO 景气度" in report["report_markdown"]
    assert report["input_data_snapshot"]["industry_cache"]["coverage"] == 0.9
    assert {node["node_type"] for node in report["nodes"]} >= {"upstream", "midstream", "downstream", "application", "risk"}
    listed = db.list_industry_chain_reports()
    assert listed[0]["chain_name"] == "光模块/CPO"


def test_industry_chain_analysis_consumes_sealed_snapshot_without_cache_read(tmp_path):
    root = make_root(tmp_path)
    db, secrets = make_db(root)
    service = IndustryChainService(root, db, secrets, client=FakeLLM())
    run = db.create_research_run(
        module="industry",
        subject={"chain_name": "光模块/CPO"},
        request_payload={"depth": "deep"},
    )
    snapshot = db.create_data_snapshot(
        run_id=run["id"], module="industry", subject=run["subject"], analysis_cutoff="2026-07-06T10:00:00+08:00"
    )
    payloads = {
        "industry.market": {"coverage": 1.0, "ranking": [{"industry": "通信设备", "rank": 1}]},
        "industry.constituents": {"leaders": ["中际旭创", "新易盛"]},
        "industry.reports": {"reports": [{"title": "光模块景气跟踪"}]},
        "industry.news_and_policy": {"news": [{"title": "算力基础设施政策"}]},
        "industry.overseas_mapping": {"items": [{"entity": "英伟达", "change": 1.2}]},
    }
    for key, payload in payloads.items():
        db.save_snapshot_item(snapshot["id"], {
            "requirement_key": key,
            "data_type": key,
            "entity_type": "industry",
            "entity_id": "光模块/CPO",
            "provider": "eastmoney_research",
            "original_source": "东方财富",
            "fetched_at": "2026-07-06T10:00:00+08:00",
            "data_cutoff": "2026-07-06T10:00:00+08:00",
            "status": "loaded",
            "primary_source_verified": "否",
            "normalized_payload": payload,
        })
    snapshot = db.seal_data_snapshot(snapshot["id"])
    service._input_snapshot = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("不得读取旧缓存"))

    report = service.generate_from_snapshot({
        "chain_name": "光模块/CPO",
        "profile_id": "model",
        "focus": "海外AI资本开支、交换机迭代、A股映射",
        "depth": "deep",
    }, snapshot)

    assert report["snapshot_id"] == snapshot["id"]
    assert report["input_data_snapshot"]["industry_cache"]["coverage"] == 1.0
    assert f"快照编号：`{snapshot['id']}`" in report["report_markdown"]
    assert "| 数据类型 | 原始数据源 | 获取时间 | 数据截止日 | 状态 |" in report["report_markdown"]


def test_trade_attribution_saves_trade_and_review_metrics(tmp_path):
    root = make_root(tmp_path)
    db, secrets = make_db(root)
    client = FakeLLM()
    service = AttributionService(root, db, secrets, client=client)

    trade = service.save_trade({
        "trade_date": "2026-06-20",
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "action": "buy",
        "price": 100.0,
        "quantity": 100,
        "fee": 5.0,
        "trade_reason": "看好CPO景气",
        "thesis": "海外AI资本开支上行",
    })
    review = service.generate_review({
        "trade_id": trade["id"],
        "profile_id": "model",
        "current_price": 112.0,
        "benchmark_return": 0.02,
        "industry_return": 0.06,
        "plan_followed": True,
    })

    assert review["trade_record_id"] == trade["id"]
    assert review["unrealized_pnl"] == 1195.0
    assert round(review["pnl_pct"], 4) == 0.1194
    assert round(review["excess_return_vs_benchmark"], 4) == 0.0994
    assert round(review["attribution_stock_alpha"], 4) == 0.0594
    assert "个股 alpha" in review["review_conclusion"]
    assert db.list_trade_attributions()[0]["trade_record_id"] == trade["id"]


def test_frontend_wires_industry_and_attribution_pages(tmp_path):
    from http_smoke_helpers import LiveAdvisorServer, inspect_html

    with LiveAdvisorServer(tmp_path) as srv:
        assert isinstance(srv.app.industry, IndustryChainService)
        assert isinstance(srv.app.attribution, AttributionService)

        status, _, html = srv.get_text("/")
        assert status == 200
        dom = inspect_html(html)
        assert {"industry", "attribution"}.issubset(dom.data_views)
        assert {
            "view-industry",
            "generate-industry-report",
            "view-attribution",
            "save-trade",
            "generate-attribution",
        }.issubset(dom.ids)

        code, ind_reports = srv.get_json("/api/industry/reports")
        assert code == 200 and isinstance(ind_reports, list)

        code, saved = srv.post_json(
            "/api/attribution/trades",
            {
                "stock_code": "300408.SZ",
                "stock_name": "三环集团",
                "trade_date": "2026-12-18",
                "direction": "buy",
                "price": 38.5,
                "quantity": 1000,
                "reason": "MLCC 稼动率改善",
            },
        )
        assert code == 201 and saved["trade"]["stock_code"] == "300408.SZ"

        code, trades = srv.get_json("/api/attribution/trades")
        assert code == 200 and len(trades) == 1

        code, reviews = srv.get_json("/api/attribution/reviews")
        assert code == 200 and isinstance(reviews, list)
