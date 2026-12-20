from __future__ import annotations

import base64
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from advisor.connectors.eastmoney_connector import EastmoneyConnector
from advisor.web.db import ResearchDatabase
from advisor.web.secrets import MemorySecretStore
from advisor.web.stock_deep_dive import StockDeepDiveService, _normalize_quote, normalize_stock_code


class FakeLLM:
    supports_mock_fallback = True

    def __init__(self):
        self.messages = []
        self.calls = []

    def complete(self, profile, api_key, messages, **kwargs):
        self.calls.append({"profile": profile, "messages": messages, "kwargs": kwargs})
        self.messages = messages
        assert kwargs["module_name"] == "stock_deep_dive"
        assert kwargs["prompt_version"] == "enterprise_fundamental_research-1.0"
        content = "\n".join(message["content"] for message in messages)
        assert "# 企业基本面研究与估值 Skill" in content
        assert "references/01-公司概况分析-Skill.md" in content
        assert "# 行业研究范式：AI算力与光模块" not in content
        assert "来源等级" in content
        assert "数据缺口" in content
        assert "估值单位校验" in content
        assert "东方财富行情" in content
        assert "重点看CPO" in content
        return "## 个股结论\n\n中际旭创需要跟踪海外 AI 资本开支和当日资金反馈。", {"mode": "fake"}


class ChunkReadingLLM:
    supports_mock_fallback = True

    def __init__(self):
        self.reader_calls = []
        self.final_messages = []

    def complete(self, profile, api_key, messages, **kwargs):
        module = kwargs["module_name"]
        if module == "stock_cninfo_reader":
            content = "\n".join(message["content"] for message in messages)
            self.reader_calls.append(content)
            assert len(content) < 26000
            assert "请研读以下巨潮一级来源文本分块" in content
            return "分块摘要：海外AI收入增长、客户集中度和现金流风险需要核验。", {"mode": "fake", "input_tokens": 1000}
        assert module == "stock_deep_dive"
        self.final_messages = messages
        final_prompt = "\n".join(message["content"] for message in messages)
        assert "# 巨潮本地公告/财报分块阅读结果" in final_prompt
        assert "分块摘要：海外AI收入增长、客户集中度和现金流风险需要核验" in final_prompt
        assert len(final_prompt) < 90000
        return "## 个股结论\n\n已基于定报分块研读形成结论。", {"mode": "fake", "input_tokens": 2000}


class TwoStageRoutingLLM:
    supports_mock_fallback = True

    def __init__(self):
        self.reader_profiles = []
        self.analysis_profiles = []

    def complete(self, profile, api_key, messages, **kwargs):
        module = kwargs["module_name"]
        if module == "stock_cninfo_reader":
            self.reader_profiles.append(profile["id"])
            content = "\n".join(message["content"] for message in messages)
            assert "营业收入" in content or "净利润" in content
            return "粗读底稿：营业收入增长，净利润改善，表格候选已保留。", {"mode": "fake"}
        assert module == "stock_deep_dive"
        self.analysis_profiles.append(profile["id"])
        content = "\n".join(message["content"] for message in messages)
        assert "粗读底稿：营业收入增长" in content
        assert "# 财务表格候选抽取" in content
        return "## 个股结论\n\n精读模型已基于粗读底稿和财务表格候选完成分析。", {"mode": "fake"}


class ProfileCaptureLLM:
    supports_mock_fallback = True

    def __init__(self):
        self.calls = []
        self.messages = []

    def complete(self, profile, api_key, messages, **kwargs):
        self.calls.append({"profile": dict(profile), "kwargs": dict(kwargs)})
        self.messages = messages
        return "## 个股结论\n\n模型已输出完整报告。\n\n## 最终结论\n\n完成。", {"mode": "fake", "completion_tokens": 1200}


class TruncatedFinalLLM:
    supports_mock_fallback = True

    def complete(self, profile, api_key, messages, **kwargs):
        return "## 数据口径与来源声明\n\n| 数据类别 | 来源 |\n|---|---|", {
            "mode": "fake",
            "completion_tokens": int(profile.get("max_tokens") or 0),
            "completion_tokens_details": {"reasoning_tokens": int(profile.get("max_tokens") or 0) - 100},
        }


class FakeQuoteConnector:
    def __init__(self):
        self.calls = []

    def stock_quote(self, stock_code, stock_name=""):
        self.calls.append((stock_code, stock_name))
        return {
            "source": "eastmoney_api",
            "stock_code": stock_code,
            "stock_name": stock_name,
            "fetched_at": "2026-06-23T10:31:00+08:00",
            "trading_day": "2026-06-23",
            "latest_price": 137.5,
            "day_change_pct": 2.65,
            "day_change": 3.55,
            "turnover_rate": 4.2,
            "amount": 1280000000,
            "raw": {"mock": True},
        }


class FakeAStockDataConnector:
    def __init__(self):
        self.calls = []

    def fetch_stock_bundle(self, stock_code, stock_name, research_mode):
        self.calls.append((stock_code, stock_name, research_mode))
        return {
            "status": "loaded",
            "stock_code": stock_code,
            "stock_name": stock_name,
            "fetched_at": "2026-06-23T10:30:00+08:00",
            "market": {
                "tencent_quote": {
                    "status": "loaded",
                    "data": {"price": 137.5, "pe_ttm": 42.1, "pb": 8.2},
                    "provenance": {"data_type": "实时行情", "original_source": "腾讯财经"},
                },
            },
            "financial": {
                "mootdx_finance": {
                    "status": "loaded",
                    "data": {"eps": 1.25, "roe": 12.4},
                    "provenance": {"data_type": "财务快照", "original_source": "通达信/mootdx"},
                },
                "income_statement": {
                    "status": "loaded",
                    "data": [{"报告期": "2026-03-31", "营业收入": "1000000000", "净利润": "200000000"}],
                    "provenance": {"data_type": "利润表", "original_source": "新浪财经", "primary_source_verified": "否"},
                },
            },
            "business": {
                "company_info": {"status": "loaded", "data": {"industry": "通信设备"}},
                "f10": {"status": "loaded", "data": {"公司概况": "高速光模块供应商"}},
            },
            "announcements": {
                "cninfo": {
                    "status": "loaded",
                    "data": [{"date": "2026-04-25", "title": "2025年年度报告", "url": "https://www.cninfo.com.cn/demo"}],
                    "provenance": {"data_type": "公告", "original_source": "巨潮资讯", "primary_source_verified": "否"},
                },
            },
            "data_gaps": [],
        }


def make_root(tmp_path: Path) -> Path:
    root = tmp_path
    (root / "prompts").mkdir()
    (root / "prompts" / "stock_deep_dive_report.md").write_text(
        "# 个股深度研究 Prompt\n\n请结合 {{stock_code}} {{stock_name}} 的公告、财务、行业与行情。", encoding="utf-8"
    )
    (root / "data_cache" / "cninfo" / "300308").mkdir(parents=True)
    (root / "data_cache" / "cninfo" / "300308" / "2026_q1.txt").write_text(
        "2026年一季报：公司光模块业务增长，海外客户需求延续。", encoding="utf-8"
    )
    (root / "data_cache" / "cninfo" / "300308" / "2025_annual.txt").write_text(
        "2025年年报：800G和1.6T光模块为核心业务方向。", encoding="utf-8"
    )
    source_skill = Path(__file__).resolve().parents[1] / "skills" / "enterprise-fundamental-research-skill"
    shutil.copytree(source_skill, root / "skills" / "enterprise-fundamental-research-skill")
    return root


def test_normalize_stock_code_infers_exchange():
    assert normalize_stock_code("300308") == "300308.SZ"
    assert normalize_stock_code("000001") == "000001.SZ"
    assert normalize_stock_code("600519") == "600519.SH"
    assert normalize_stock_code("688041") == "688041.SH"
    assert normalize_stock_code("300857.SZ") == "300857.SZ"


def test_eastmoney_stock_quote_uses_point_in_time_finance_query():
    class RecordingEastmoney(EastmoneyConnector):
        def __init__(self):
            self.query = ""

        def finance_data(self, query):
            self.query = query
            return {"rows": [{"代码": "300308", "最新价": 137.5, "涨跌幅": 2.65}]}

    connector = RecordingEastmoney()
    payload = connector.stock_quote("300308.SZ", "中际旭创")

    assert "300308.SZ" in connector.query
    assert "中际旭创" in connector.query
    assert "最新价" in connector.query
    assert "涨跌幅" in connector.query
    assert "成交额" in connector.query
    assert payload["source"] == "eastmoney_api"
    assert payload["raw"]["rows"][0]["最新价"] == 137.5


def test_normalize_quote_parses_eastmoney_name_map_table_snapshot():
    quote = _normalize_quote({
        "source": "eastmoney_api",
        "stock_code": "300308.SZ",
        "stock_name": "中际旭创",
        "fetched_at": "2026-06-23T16:38:21+08:00",
        "raw": {
            "data": {
                "searchDataResultDTO": {
                    "dataTableDTOList": [{
                        "table": {
                            "f20": ["1.461万亿"],
                            "f23": ["42.17"],
                            "f4": ["-72.32"],
                            "f115": ["97.73"],
                            "f3": ["-5.23%"],
                            "f6": ["389.6亿元"],
                            "f5": ["2918万"],
                            "f2": ["1310.01"],
                            "f8": ["2.63%"],
                            "headName": ["2026-06-23 16:38"],
                        },
                        "rawTable": {
                            "f20": ["1460968532056"],
                            "f23": ["42.17"],
                            "f4": ["-72.32"],
                            "f115": ["97.73"],
                            "f3": ["-5.23"],
                            "f6": ["38963677904.18"],
                            "f5": ["29177335"],
                            "f2": ["1310.01"],
                            "f8": ["2.63"],
                            "headName": ["2026-06-23 16:38"],
                        },
                        "nameMap": {
                            "f20": "总市值",
                            "f23": "市净率",
                            "f4": "涨跌额",
                            "f115": "市盈率PE(TTM)",
                            "f3": "涨跌幅",
                            "f6": "成交额",
                            "f5": "成交量",
                            "f2": "最新价",
                            "f8": "换手率",
                        },
                    }]
                }
            }
        },
    })

    assert quote["latest_price"] == 1310.01
    assert quote["day_change_pct"] == -5.23
    assert quote["day_change"] == -72.32
    assert quote["amount"] == 38963677904.18
    assert quote["volume"] == 29177335
    assert quote["turnover_rate"] == 2.63
    assert quote["market_cap"] == 1460968532056
    assert quote["pe"] == 97.73
    assert quote["pb"] == 42.17
    assert quote["trading_day"] == "2026-06-23 16:38"


def test_generate_stock_report_saves_premise_table_with_point_in_time_quote(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    secrets = MemorySecretStore()
    client = FakeLLM()
    service = StockDeepDiveService(
        root,
        db,
        secrets,
        client=client,
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    result = service.generate({
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "profile_id": "openai",
        "focus": "重点看CPO和海外AI资本开支",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    assert result["stock_code"] == "300308.SZ"
    assert result["stock_name"] == "中际旭创"
    assert "## 分析前提" in result["report_markdown"]
    assert "| 东方财富行情 | 已获取 | 2026-06-23T10:31:00+08:00 | 当日涨跌幅、成交额、换手率纳入技术与资金反馈判断 |" in result["report_markdown"]
    assert "当日涨跌幅：2.65%" in result["report_markdown"]
    assert "## 个股结论" in result["report_markdown"]
    assert service.quote_connector.calls == [("300308.SZ", "中际旭创")]

    listed = db.list_stock_deep_dive_reports()
    assert listed[0]["stock_code"] == "300308.SZ"
    assert listed[0]["research_mode"] == "unified"
    loaded = db.get_stock_deep_dive_report(result["id"])
    assert loaded is not None
    assert loaded["technical_snapshot"]["quote"]["day_change_pct"] == 2.65
    assert loaded["business_snapshot"]["cninfo_cache"]["text_file_count"] == 2
    assert loaded["prompt_version"] == "enterprise_fundamental_research-1.0"
    assert loaded["report_json"]["research_mode"] == "unified"
    assert loaded["report_json"]["primary_framework"] is None
    assert "references/09-估值单位校验与模型自检.md" in loaded["report_json"]["loaded_files"]
    assert Path(loaded["report_json"]["archive_report_path"]).is_file()
    assert Path(loaded["report_json"]["archive_source_log_path"]).is_file()


def test_generate_stock_report_persists_a_stock_data_financial_bundle(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    secrets = MemorySecretStore()
    client = FakeLLM()
    stock_data = FakeAStockDataConnector()
    service = StockDeepDiveService(
        root,
        db,
        secrets,
        client=client,
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=stock_data,
    )

    result = service.generate({
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "profile_id": "openai",
        "research_mode": "standard",
        "focus": "重点看CPO和财务质量",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    assert stock_data.calls == [("300308.SZ", "中际旭创", "unified")]
    assert result["financial_snapshot"]["income_statement"]["data"][0]["营业收入"] == "1000000000"
    assert result["business_snapshot"]["a_stock_data"]["company_info"]["data"]["industry"] == "通信设备"
    assert any(source["type"] == "a_stock_data" for source in result["source_list"])
    assert "## a-stock-data 数据来源与核验" in result["report_markdown"]
    assert "| 利润表 | 新浪财经 | loaded |" in result["report_markdown"]
    assert "是否经过一级来源核验" in result["report_markdown"]
    prompt = "\n".join(message["content"] for message in client.messages)
    assert "# a-stock-data 结构化公司与财务数据" in prompt
    assert "1000000000" in prompt
    assert "2025年年度报告" in prompt


def test_generate_stock_report_uses_cninfo_text_downloaded_during_collection(tmp_path):
    class DownloadingAStockDataConnector(FakeAStockDataConnector):
        def __init__(self, root: Path):
            super().__init__()
            self.root = root

        def fetch_stock_bundle(self, stock_code, stock_name, research_mode):
            folder = self.root / "data_cache" / "cninfo" / "300308"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "downloaded_2025_annual.txt").write_text(
                "自动下载的2025年年度报告正文：海外AI收入增长，但客户集中度需要核验。",
                encoding="utf-8",
            )
            return super().fetch_stock_bundle(stock_code, stock_name, research_mode)

    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    secrets = MemorySecretStore()
    client = FakeLLM()
    service = StockDeepDiveService(
        root,
        db,
        secrets,
        client=client,
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=DownloadingAStockDataConnector(root),
    )

    result = service.generate({
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "profile_id": "openai",
        "research_mode": "standard",
        "focus": "重点看CPO和财报正文",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    assert result["business_snapshot"]["cninfo_cache"]["text_file_count"] == 3
    prompt = "\n".join(message["content"] for message in client.messages)
    assert "自动下载的2025年年度报告正文" in prompt


def test_generate_stock_report_summarizes_large_cninfo_documents_before_final_prompt(tmp_path):
    root = make_root(tmp_path)
    folder = root / "data_cache" / "cninfo" / "300308"
    (folder / "2025_annual_large.txt").write_text(
        "标题：2025年年度报告\n"
        + ("主营业务与经营情况讨论。海外AI收入增长，客户集中度需要核验。\n" * 2800)
        + ("风险因素：现金流、库存、汇率和海外资本开支可能波动。\n" * 1800),
        encoding="utf-8",
    )
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    profile = db.save_profile({
        "id": "chunk-model",
        "name": "分块模型",
        "provider_type": "mock",
        "base_url": "https://example.com/v1",
        "model": "mock-large-context",
        "api_style": "openai_chat",
        "context_tokens": 32000,
    })
    assert profile["context_tokens"] == 32000
    client = ChunkReadingLLM()
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=client,
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    result = service.generate({
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "profile_id": "chunk-model",
        "research_mode": "standard",
        "focus": "重点看年报正文和客户集中度",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    assert len(client.reader_calls) >= 2
    assert result["report_json"]["cninfo_reading"]["mode"] == "chunked"
    assert result["report_json"]["cninfo_reading"]["chunk_count"] == len(client.reader_calls)
    assert "已基于定报分块研读" in result["report_markdown"]


def test_generate_stock_report_uses_separate_reader_and_analysis_models(tmp_path):
    root = make_root(tmp_path)
    folder = root / "data_cache" / "cninfo" / "300308"
    (folder / "2025_annual_tables.txt").write_text(
        "标题：2025年年度报告\n营业收入 100 120 160\n净利润 20 25 38\n"
        + ("管理层讨论：海外AI客户需求延续，客户集中度需要核验。\n" * 80),
        encoding="utf-8",
    )
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.save_profile({
        "id": "reader-model",
        "name": "长上下文粗读模型",
        "provider_type": "mock",
        "base_url": "https://example.com/v1",
        "model": "reader",
        "api_style": "openai_chat",
        "context_tokens": 128000,
    })
    db.save_profile({
        "id": "analysis-model",
        "name": "强推理精读模型",
        "provider_type": "mock",
        "base_url": "https://example.com/v1",
        "model": "analysis",
        "api_style": "openai_chat",
        "context_tokens": 32000,
    })
    client = TwoStageRoutingLLM()
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=client,
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    result = service.generate({
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "profile_id": "analysis-model",
        "reader_profile_id": "reader-model",
        "document_mode": "text_table",
        "research_mode": "standard",
        "focus": "重点看财务表格和客户集中度",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    assert client.reader_profiles == ["reader-model"]
    assert client.analysis_profiles == ["analysis-model"]
    assert result["report_json"]["reader_profile_id"] == "reader-model"
    assert result["report_json"]["analysis_profile_id"] == "analysis-model"
    assert result["report_json"]["document_mode"] == "text_table"
    assert result["report_json"]["cninfo_reading"]["mode"] == "reader_digest"
    assert "精读模型已基于粗读底稿" in result["report_markdown"]


def test_stock_generation_updates_rough_and_final_analysis_progress(tmp_path):
    root = make_root(tmp_path)
    folder = root / "data_cache" / "cninfo" / "300308"
    (folder / "2025_annual_progress.txt").write_text(
        "标题：2025年年度报告\n营业收入 100 120 160\n净利润 20 25 38\n"
        + ("海外AI客户需求延续，客户集中度需要核验。\n" * 40),
        encoding="utf-8",
    )
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.save_profile({
        "id": "reader-model",
        "name": "长上下文粗读模型",
        "provider_type": "mock",
        "base_url": "https://example.com/v1",
        "model": "reader",
        "api_style": "openai_chat",
    })
    db.save_profile({
        "id": "analysis-model",
        "name": "强推理精读模型",
        "provider_type": "mock",
        "base_url": "https://example.com/v1",
        "model": "analysis",
        "api_style": "openai_chat",
    })
    run = db.create_research_run(
        module="stock",
        subject={"stock_code": "300308.SZ"},
        request_payload={"profile_id": "analysis-model", "reader_profile_id": "reader-model"},
        profile_id="analysis-model",
        model_name="analysis",
    )
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=TwoStageRoutingLLM(),
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    service.generate({
        "_run_id": run["id"],
        "stock_code": "300308",
        "profile_id": "analysis-model",
        "reader_profile_id": "reader-model",
        "document_mode": "auto",
        "research_mode": "standard",
        "focus": "重点看财务表格",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    updated = db.get_research_run(run["id"])
    assert updated["stage"] == "analyzing_final"
    assert updated["progress_total"] == 3
    assert updated["progress_completed"] == 2


def test_glm52_stock_final_analysis_uses_large_output_budget(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.save_profile({
        "id": "glm52",
        "name": "GLM5.2",
        "provider_type": "mock",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-5.2",
        "api_style": "openai_chat",
        "context_tokens": 1_000_000,
        "output_char_budget": 50_000,
        "max_tokens": 10000,
        "timeout": 120,
    })
    client = ProfileCaptureLLM()
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=client,
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    service.generate({
        "stock_code": "300308",
        "profile_id": "glm52",
        "research_mode": "standard",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    final_call = next(call for call in client.calls if call["kwargs"]["module_name"] == "stock_deep_dive")
    assert final_call["profile"]["model"] == "glm-5.2"
    assert final_call["profile"]["context_tokens"] == 1_000_000
    assert final_call["profile"]["output_char_budget"] == 50_000
    assert final_call["profile"]["max_tokens"] >= 128000
    assert final_call["profile"]["timeout"] >= 600
    final_prompt = "\n".join(message["content"] for message in client.messages)
    assert "输出正文预算：50000字" in final_prompt
    assert "API 输出 Token 上限仅用于防止接口提前截断" in final_prompt


def test_truncated_stock_final_answer_is_not_saved_as_complete_report(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.save_profile({
        "id": "glm52",
        "name": "GLM5.2",
        "provider_type": "mock",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-5.2",
        "api_style": "openai_chat",
        "context_tokens": 1_000_000,
        "max_tokens": 10000,
        "timeout": 600,
    })
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=TruncatedFinalLLM(),
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    with pytest.raises(ValueError, match="模型输出疑似截断"):
        service.generate({
            "stock_code": "300308",
            "profile_id": "glm52",
            "research_mode": "standard",
            "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
        })

    assert db.list_stock_deep_dive_reports() == []


def test_generate_dcf_mode_loads_dcf_resources_and_archives_model(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    client = FakeLLM()
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=client,
        quote_connector=FakeQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    result = service.generate({
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "profile_id": "openai",
        "research_mode": "dcf",
        "focus": "重点看CPO，并建立FCFF DCF",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    loaded_files = result["report_json"]["loaded_files"]
    assert result["report_json"]["research_mode"] == "unified"
    assert "references/10-FCFF自由现金流DCF模型-Skill.md" in loaded_files
    assert "models/FCFF_DCF_Template.md" in loaded_files
    assert not result["report_json"].get("archive_model_path")


def test_quote_failure_degrades_to_explicit_data_gap_instead_of_blocking(tmp_path):
    class FailingQuoteConnector:
        def stock_quote(self, stock_code, stock_name=""):
            raise RuntimeError("行情接口暂时不可用")

    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=FakeLLM(),
        quote_connector=FailingQuoteConnector(),
        stock_data_connector=FakeAStockDataConnector(),
    )

    result = service.generate({
        "stock_code": "300308",
        "stock_name": "中际旭创",
        "profile_id": "openai",
        "focus": "重点看CPO和海外AI资本开支",
        "now": datetime(2026, 6, 23, 10, 32, tzinfo=ZoneInfo("Asia/Shanghai")),
    })

    assert "| 东方财富行情 | 获取失败" in result["report_markdown"]
    assert "行情接口暂时不可用" in result["report_markdown"]
    assert result["technical_snapshot"]["quote"]["status"] == "missing"


def test_frontend_wires_stock_deep_dive_page():
    project_root = Path(__file__).resolve().parents[1]
    html = (project_root / "src" / "advisor" / "web" / "static" / "index.html").read_text(encoding="utf-8")
    script = (project_root / "src" / "advisor" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    styles = (project_root / "src" / "advisor" / "web" / "static" / "styles.css").read_text(encoding="utf-8")

    assert 'data-view="stocks"' in html
    assert 'id="view-stocks"' in html
    assert "a-stock-data" in html
    assert 'id="stock-code"' in html
    assert 'id="stock-name"' not in html
    assert 'id="stock-document-title"' not in html
    assert 'id="stock-reader-profile"' in html
    assert 'id="stock-profile"' in html
    assert 'id="stock-document-mode"' in html
    assert 'id="stock-research-mode"' in html
    assert 'id="profile-context-tokens"' in html
    assert 'id="profile-output-chars"' in html
    assert 'id="profile-timeout"' in html
    assert "输出正文预算" in html
    assert "API输出Token上限" in html
    assert 'id="stock-research-mode" value="unified"' in html
    assert 'id="generate-stock-report"' in html
    assert 'id="stock-document-file"' in html
    assert "multiple" in html[html.index('id="stock-document-file"') : html.index('id="stock-document-file"') + 220]
    assert ".txt" in html and ".doc" in html and ".docx" in html and ".pdf" in html
    assert 'id="upload-stock-document"' in html
    assert "历史个股报告" in html
    assert html.index('id="stock-report-list"') < html.index('class="stock-generator"', html.index('id="view-stocks"'))
    assert "/api/stocks/documents/upload" in script
    assert "for (const file of files)" in script
    assert "/api/research-runs" in script
    assert "/api/stocks/reports" in script
    assert "renderStockReports" in script
    assert "正在粗读年报/季报材料" in script
    assert "正在精读并生成个股报告" in script
    assert "formatEta" in script
    assert "formatElapsed" in script
    assert "已用" in script
    assert "预计还需" in script
    assert 'const researchMode = $("#stock-research-mode").value;' in script
    assert 'const readerProfile = $("#stock-reader-profile").value;' in script
    assert 'const documentMode = $("#stock-document-mode").value;' in script
    assert 'const stockName = $("#stock-name").value.trim();' not in script
    assert 'const title = $("#stock-document-title").value.trim();' not in script
    assert 'context_tokens: Number($("#profile-context-tokens").value)' in script
    assert 'output_char_budget: Number($("#profile-output-chars").value)' in script
    assert 'timeout: Number($("#profile-timeout").value)' in script
    assert "reader_profile_id: readerProfile" in script
    assert "document_mode: documentMode" in script
    assert "research_mode: researchMode" in script
    assert "report.report_chars" in script
    assert "可能不完整" in script
    assert "report.report_json?.research_mode" in script
    assert ".report-browser{overflow:auto}" in styles


def test_generate_from_sealed_snapshot_does_not_call_connectors(tmp_path):
    class ExplodingConnector:
        def stock_quote(self, *args, **kwargs):
            raise AssertionError("analysis layer must not call quote connector")

        def fetch_stock_bundle(self, *args, **kwargs):
            raise AssertionError("analysis layer must not call data connector")

    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    run = db.create_research_run(
        module="stock",
        subject={"stock_code": "300308.SZ", "stock_name": "中际旭创"},
        request_payload={"research_mode": "standard"},
    )
    snapshot = db.create_data_snapshot(
        run_id=run["id"], module="stock", subject=run["subject"], analysis_cutoff="2026-07-06T10:00:00+08:00"
    )
    payloads = {
        "stock.market_and_valuation": {"quote": {"status": "loaded", "data": {
            "price": 137.5, "day_change_pct": 2.65, "day_change": 3.55,
            "amount_wan": 128000, "turnover_pct": 4.2,
        }}},
        "stock.financial_statements": {"income_statement": {"status": "loaded", "data": [{"营业收入": "1000000000"}]}},
        "stock.company_and_f10": {"company_info": {"status": "loaded", "data": {"industry": "通信设备"}}},
        "stock.announcements": {"cninfo": {"status": "loaded", "data": [{"title": "2025年年度报告"}]}},
        "stock.research_and_expectations": {"reports": []},
        "stock.market_signals": {"fund_flow": []},
        "stock.risk_and_capital": {"lockup": []},
    }
    for key, payload in payloads.items():
        db.save_snapshot_item(snapshot["id"], {
            "requirement_key": key,
            "data_type": key,
            "entity_type": "stock",
            "entity_id": "300308.SZ",
            "provider": "a_stock_data",
            "original_source": "测试来源",
            "fetched_at": "2026-07-06T10:00:00+08:00",
            "data_cutoff": "2026-07-06T10:00:00+08:00",
            "status": "loaded",
            "primary_source_verified": "否",
            "normalized_payload": payload,
        })
    snapshot = db.seal_data_snapshot(snapshot["id"])
    client = FakeLLM()
    service = StockDeepDiveService(
        root,
        db,
        MemorySecretStore(),
        client=client,
        quote_connector=ExplodingConnector(),
        stock_data_connector=ExplodingConnector(),
    )

    result = service.generate_from_snapshot({
        "stock_code": "300308.SZ",
        "stock_name": "中际旭创",
        "profile_id": "openai",
        "research_mode": "standard",
        "focus": "重点看CPO",
        "now": datetime(2026, 7, 6, 10, 1, tzinfo=ZoneInfo("Asia/Shanghai")),
    }, snapshot)

    assert result["snapshot_id"] == snapshot["id"]
    assert result["financial_snapshot"]["income_statement"]["data"][0]["营业收入"] == "1000000000"
    assert not result["business_snapshot"]["cninfo_cache"].get("documents")
    assert "800G和1.6T光模块" not in client.messages[-1]["content"]
    assert f"快照编号：`{snapshot['id']}`" in result["report_markdown"]
    assert len([item for item in result["source_list"] if item["type"] == "a_stock_data_snapshot"]) == 7


def test_upload_cninfo_document_saves_text_cache_for_stock_analysis(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    service = StockDeepDiveService(root, db, MemorySecretStore(), client=FakeLLM())

    result = service.save_cninfo_upload({
        "stock_code": "300308",
        "title": "2026年第一季度报告",
        "filename": "q1.txt",
        "content_base64": base64.b64encode(
            "2026年第一季度报告：客户需求延续。\n营业收入 100 120 140\n净利润 20 25 30\n".encode("utf-8")
        ).decode("ascii"),
    })

    assert result["saved"] is True
    assert result["cache"]["text_file_count"] == 3
    saved = Path(result["text_path"])
    assert saved.is_file()
    assert "客户需求延续" in saved.read_text(encoding="utf-8")
    assert Path(result["table_path"]).is_file()
    assert "营业收入" in Path(result["table_path"]).read_text(encoding="utf-8")


def test_upload_cninfo_docx_extracts_text_cache_for_stock_analysis(tmp_path):
    root = make_root(tmp_path)
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    service = StockDeepDiveService(root, db, MemorySecretStore(), client=FakeLLM())
    document_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:r><w:t>2025年年度报告：光模块收入继续提升。</w:t></w:r></w:p>
    <w:p><w:r><w:t>2026年一季度报告：海外AI客户需求延续。</w:t></w:r></w:p>
  </w:body>
</w:document>"""
    docx_path = tmp_path / "annual_and_q1.docx"
    with zipfile.ZipFile(docx_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", document_xml)

    result = service.save_cninfo_upload({
        "stock_code": "300308",
        "title": "2025年年度报告与2026年一季报",
        "filename": "annual_and_q1.docx",
        "content_base64": base64.b64encode(docx_path.read_bytes()).decode("ascii"),
    })

    assert result["saved"] is True
    assert result["extracted_chars"] > 0
    saved = Path(result["text_path"])
    assert saved.is_file()
    saved_text = saved.read_text(encoding="utf-8")
    assert "光模块收入继续提升" in saved_text
    assert "海外AI客户需求延续" in saved_text


def test_uploaded_cninfo_document_is_prioritized_when_reader_budget_is_tight(tmp_path):
    root = make_root(tmp_path)
    folder = root / "data_cache" / "cninfo" / "000725"
    folder.mkdir(parents=True)
    (folder / "2025-04-22_1223193313_2024年年度报告.txt").write_text(
        "标题：2024年年度报告\n" + ("旧年报长正文。\n" * 20000),
        encoding="utf-8",
    )
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    service = StockDeepDiveService(root, db, MemorySecretStore(), client=FakeLLM())
    service.save_cninfo_upload({
        "stock_code": "000725",
        "title": "2026年半年度业绩预告",
        "filename": "000725_2026_half_year_forecast.txt",
        "content_base64": base64.b64encode(
            "业绩预告核心事实：归母净利润预计增长，柔性 OLED 稼动率改善。".encode("utf-8")
        ).decode("ascii"),
    })

    cninfo = service._cninfo_cache("000725.SZ")
    direct_pack, meta = service._cninfo_direct_pack(cninfo, budget_chars=12000)

    assert "业绩预告核心事实：归母净利润预计增长" in direct_pack
    assert meta["documents"][0]["source_origin"] == "upload"
    assert meta["documents"][0]["included_chars"] > 0


def test_server_wires_stock_routes_and_bootstrap(tmp_path):
    from advisor.web.routes import list_registered_routes
    from advisor.web.server import AdvisorWebApp
    from advisor.web.db import ResearchDatabase
    from advisor.web.secrets import MemorySecretStore

    routes = list_registered_routes()
    assert "/api/stocks/reports" in routes["GET"]["exact"]
    assert "/api/stocks/reports/generate" in routes["POST"]["exact"]
    assert "/api/stocks/documents/upload" in routes["POST"]["exact"]
    assert r"/api/stocks/reports/([a-f0-9]+)" in routes["GET"]["patterns"]

    app = AdvisorWebApp(tmp_path, db=ResearchDatabase(tmp_path / "advisor.sqlite3"), secrets=MemorySecretStore())
    assert isinstance(app.stocks, StockDeepDiveService)
    assert "stock_reports" in app.bootstrap()
