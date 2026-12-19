from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from advisor.web.db import ResearchDatabase
from advisor.web.jobs import DataJobManager
from advisor.web.secrets import MemorySecretStore
from advisor.analysis.eastmoney_rotation import parse_industry_tables


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _write_batch(root: Path, folder: str, batch: int, fetched_at: datetime | None) -> Path:
    path = root / "data_cache" / "raw" / folder / f"batch_{batch:02d}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "requested": [f"样本{batch}"],
        "query": "测试查询",
        "response": {"data": {"searchDataResultDTO": {"dataTableDTOList": []}}},
    }
    if fetched_at:
        payload["fetched_at"] = fetched_at.isoformat(timespec="seconds")
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_pipeline_counts_only_industry_batches_fetched_after_shanghai_midnight(tmp_path):
    for batch in range(11):
        _write_batch(tmp_path, "eastmoney_rotation_batches", batch, datetime(2026, 6, 22, 2, 10, tzinfo=UTC))
    processed = tmp_path / "data_cache" / "processed"
    processed.mkdir(parents=True)
    (processed / "eastmoney_industry_rotation_2026-06-23.json").write_text(
        json.dumps({"date": "2026-06-23", "coverage": 1, "generated_at": "2026-06-23T01:50:00+00:00"}),
        encoding="utf-8",
    )
    db = ResearchDatabase(tmp_path / "data_cache" / "web.sqlite3")

    status = db.pipeline_status(tmp_path, now=datetime(2026, 6, 23, 9, 30, tzinfo=SHANGHAI))

    assert status["industry_batches"]["completed"] == 0
    assert status["industry_batches"]["stale"] == 11
    assert status["industry_batches"]["window_start"] == "2026-06-23T00:00:00+08:00"


def test_pipeline_resets_overseas_batches_after_latest_us_close(tmp_path):
    _write_batch(tmp_path, "eastmoney_overseas_batches", 0, datetime(2026, 6, 22, 2, 11, tzinfo=UTC))
    _write_batch(tmp_path, "eastmoney_overseas_batches", 1, datetime(2026, 6, 22, 20, 30, tzinfo=UTC))
    db = ResearchDatabase(tmp_path / "data_cache" / "web.sqlite3")

    status = db.pipeline_status(tmp_path, now=datetime(2026, 6, 23, 8, 30, tzinfo=SHANGHAI))

    assert status["overseas_batches"]["completed"] == 1
    assert status["overseas_batches"]["stale"] == 1
    assert status["overseas_batches"]["window_start"] == "2026-06-23T04:00:00+08:00"


def test_data_job_manager_reuses_only_current_window_batches(tmp_path):
    stale = _write_batch(tmp_path, "eastmoney_rotation_batches", 0, datetime(2026, 6, 22, 2, 10, tzinfo=UTC))
    fresh = _write_batch(tmp_path, "eastmoney_rotation_batches", 1, datetime(2026, 6, 23, 1, 10, tzinfo=UTC))
    db = ResearchDatabase(tmp_path / "data_cache" / "web.sqlite3")
    manager = DataJobManager(tmp_path, db, MemorySecretStore())
    now = datetime(2026, 6, 23, 9, 30, tzinfo=SHANGHAI)

    assert manager._can_reuse_batch("industry", stale, now=now) is False
    assert manager._can_reuse_batch("industry", fresh, now=now) is True


def test_industry_parser_normalizes_eastmoney_level_suffixes():
    response = {
        "data": {"searchDataResultDTO": {"dataTableDTOList": [
            {
                "entityName": "白酒Ⅱ(申万)",
                "nameMap": {"f3": "涨跌幅", "f6": "成交额", "f62": "主力净流入资金"},
                "table": {"headName": ["2026-06-22(日)"], "f3": ["2.52%"], "f6": ["123亿"], "f62": ["4.5亿"]},
            },
            {
                "entityName": "IT服务Ⅱ(申万)",
                "nameMap": {"f3": "涨跌幅", "f6": "成交额", "f62": "主力净流入资金"},
                "table": {"headName": ["2026-06-22(日)"], "f3": ["1.1%"], "f6": ["90亿"], "f62": ["1亿"]},
            },
        ]}}
    }

    names = [item.source_industry for item in parse_industry_tables(response)]

    assert names == ["白酒", "IT服务"]


def test_data_job_manager_accepts_premarket_job_type(tmp_path):
    db = ResearchDatabase(tmp_path / "data_cache" / "web.sqlite3")
    secrets = MemorySecretStore()
    secrets.set_data_source("eastmoney", "fake-key")
    manager = DataJobManager(tmp_path, db, secrets)

    assert manager._total_batches("indexes") == 1
    assert manager._total_batches("geopolitics") == 1
    assert manager._total_batches("premarket") == 19


class FakeIndexFinanceConnector:
    def __init__(self):
        self.queries = []

    def finance_data(self, query: str):
        self.queries.append(query)
        requested = [name for name in ["上证指数", "沪深300", "中证500", "中证1000", "创业板指", "科创50"] if name in query]
        return {
            "data": {
                "searchDataResultDTO": {
                    "dataTableDTOList": [
                        {
                            "entityName": f"{name}(000000.SH)",
                            "nameMap": {"f2": "收盘价", "f3": "涨跌幅", "f6": "成交额"},
                            "table": {"headName": ["2026-06-22"], "f2": ["3000.00"], "f3": ["1.23%"], "f6": ["1234亿"]},
                            "rawTable": {"headName": ["2026-06-22"], "f2": ["3000.00"], "f3": ["1.23"], "f6": ["123400000000"]},
                        }
                        for name in requested
                    ]
                }
            }
        }

    def index_klines(self, *args, **kwargs):
        raise AssertionError("指数任务不应再依赖 push2his 公共接口")


def test_index_batch_uses_eastmoney_finance_data_instead_of_public_push2his(tmp_path):
    db = ResearchDatabase(tmp_path / "data_cache" / "web.sqlite3")
    manager = DataJobManager(tmp_path, db, MemorySecretStore())
    connector = FakeIndexFinanceConnector()

    payload = manager._fetch_batch(connector, "indexes", 0)

    indexes = payload["response"]["indexes"]
    assert len(indexes) == 6
    assert {item["name"] for item in indexes} == {"上证指数", "沪深300", "中证500", "中证1000", "创业板指", "科创50"}
    assert indexes[0]["trade_date"] == "2026-06-22"
    assert indexes[0]["close"] == 3000.0
    assert indexes[0]["pct_change"] == 1.23
    assert indexes[0]["amount"] == 123400000000.0
    assert len(connector.queries) == 2


def test_empty_index_aggregation_does_not_overwrite_existing_valid_processed_cache(tmp_path):
    db = ResearchDatabase(tmp_path / "data_cache" / "web.sqlite3")
    manager = DataJobManager(tmp_path, db, MemorySecretStore())
    processed = tmp_path / "data_cache" / "processed"
    processed.mkdir(parents=True)
    output = processed / "eastmoney_indexes_2026-06-23.json"
    output.write_text(
        json.dumps({
            "date": "2026-06-23",
            "data_as_of": "2026-06-22",
            "coverage": 1.0,
            "indexes": [{"name": "创业板指", "trade_date": "2026-06-22", "pct_change": 2.52}],
            "missing": [],
            "generated_at": "keep-me",
            "source_window_start": "2026-06-23T00:00:00+08:00",
            "fresh_batch_count": 1,
            "total_batches": 1,
        }),
        encoding="utf-8",
    )

    manager._aggregate_indexes(now=datetime(2026, 6, 23, 17, 0, tzinfo=SHANGHAI))

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["coverage"] == 1.0
    assert payload["generated_at"] == "keep-me"
