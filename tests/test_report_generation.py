from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from advisor.web.db import ResearchDatabase
from advisor.web.report_generation import ReportGenerationService
from advisor.web.secrets import MemorySecretStore


class FakeReportLLM:
    def __init__(self):
        self.calls = []

    def complete(self, profile, api_key, messages, **kwargs):
        assert profile["id"] == "report-model"
        assert api_key == "report-secret"
        assert "行业轮换" in messages[0]["content"]
        assert "六大A股指数" in messages[0]["content"]
        assert "半导体中期趋势" in messages[0]["content"]
        self.calls.append(messages)
        return "## 今日结论\n\n半导体保持重点观察。\n\n## 数据质量\n\n海外数据部分缺失。", {"output_tokens": 128}


def make_generation_root(tmp_path: Path, coverage: float = 1.0) -> Path:
    root = tmp_path
    (root / "config").mkdir()
    (root / "reports" / "daily").mkdir(parents=True)
    (root / "reports" / "weekly").mkdir(parents=True)
    processed = root / "data_cache" / "processed"
    processed.mkdir(parents=True)
    (root / "config" / "research_prompt.md").write_text("必须进行完整行业轮换，并标注事实与假设。", encoding="utf-8")
    (processed / "eastmoney_industry_rotation_2026-06-22.json").write_text(
        json.dumps({
            "date": "2026-06-22", "data_as_of": "2026-06-19", "coverage": coverage,
            "ranking": [{"rank": 1, "industry": "半导体", "total_score": 82}],
            "source_window_start": "2026-06-22T00:00:00+08:00",
            "fresh_batch_count": 11,
            "total_batches": 11,
        }),
        encoding="utf-8",
    )
    (processed / "eastmoney_overseas_2026-06-22.json").write_text(
        json.dumps({
            "date": "2026-06-22", "coverage": 0.75,
            "items": [{"entity": "纳斯达克", "changes": ["1.2%"]}],
            "source_window_start": "2026-06-20T04:00:00+08:00",
            "fresh_batch_count": 6,
            "total_batches": 6,
        }),
        encoding="utf-8",
    )
    (processed / "eastmoney_indexes_2026-06-22.json").write_text(
        json.dumps({
            "date": "2026-06-22",
            "data_as_of": "2026-06-19",
            "coverage": 1.0,
            "indexes": [{"name": "创业板指", "code": "399006", "trade_date": "2026-06-19", "pct_change": 2.52}],
            "source_window_start": "2026-06-22T00:00:00+08:00",
            "fresh_batch_count": 1,
            "total_batches": 1,
        }),
        encoding="utf-8",
    )
    return root


def make_service(root: Path):
    db = ResearchDatabase(root / "data_cache" / "web.sqlite3")
    db.save_profile({"id": "report-model", "name": "报告模型", "provider_type": "custom", "base_url": "https://example.com/v1", "model": "report-v1", "api_style": "openai_chat"})
    db.save_idea({"title": "半导体中期趋势", "content": "产业周期仍在，但需要观察成交拥挤。", "tags": ["半导体"]})
    secrets = MemorySecretStore()
    secrets.set("report-model", "report-secret")
    client = FakeReportLLM()
    return db, client, ReportGenerationService(root, db, secrets, client)


def test_generate_uses_selected_profile_and_creates_timestamped_report(tmp_path):
    root = make_generation_root(tmp_path)
    db, client, service = make_service(root)
    now = datetime(2026, 6, 22, 9, 35, 12, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = service.generate("report-model", now=now)

    assert result["generated_at"].startswith("2026-06-22T09:35:12")
    assert "2026-06-22_09-35-12_premarket" in result["markdown_path"]
    assert Path(result["markdown_path"]).exists()
    assert Path(result["json_path"]).exists()
    assert result["title"] == "A股盘前研究推演 - 2026-06-22 09:35"
    assert db.get_setting("report_profile_id") == "report-model"
    assert len(client.calls) == 1


def test_generate_allows_incomplete_industry_coverage_with_warning(tmp_path):
    root = make_generation_root(tmp_path, coverage=0.89)
    _, client, service = make_service(root)
    now = datetime(2026, 6, 22, 9, 35, 12, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = service.generate("report-model", now=now)

    assert client.calls
    assert result["structured"]["industry_coverage"] == 0.89
    assert "部分覆盖" in Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert "| 分析条件 | 当前状态 | 数据日期/截止时间 | 对结论的影响 |" in Path(result["markdown_path"]).read_text(encoding="utf-8")


def test_generate_allows_missing_overseas_as_downgraded_condition(tmp_path):
    root = make_generation_root(tmp_path)
    for path in (root / "data_cache" / "processed").glob("eastmoney_overseas_*.json"):
        path.unlink()
    _, client, service = make_service(root)
    now = datetime(2026, 6, 22, 16, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = service.generate("report-model", now=now)

    assert client.calls
    markdown = Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert "海外市场 | 未更新" in markdown
    assert "明日盘前预推演" in markdown


def test_generate_allows_missing_a_share_index_cache_as_downgraded_condition(tmp_path):
    root = make_generation_root(tmp_path)
    for path in (root / "data_cache" / "processed").glob("eastmoney_indexes_*.json"):
        path.unlink()
    _, client, service = make_service(root)
    now = datetime(2026, 6, 22, 9, 35, 12, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = service.generate("report-model", now=now)

    assert client.calls
    markdown = Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert "A股六大指数 | 数据缺失/降级" in markdown
    assert result["structured"]["indexes_freshness"] == "missing"


def test_generate_allows_legacy_processed_cache_but_marks_non_current(tmp_path):
    root = make_generation_root(tmp_path)
    for path in (root / "data_cache" / "processed").glob("eastmoney_*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("source_window_start", None)
        payload.pop("fresh_batch_count", None)
        payload.pop("total_batches", None)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    _, client, service = make_service(root)
    now = datetime(2026, 6, 23, 8, 30, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = service.generate("report-model", now=now)

    assert client.calls
    markdown = Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert "当前窗口未更新/参考最近缓存" in markdown
    assert result["structured"]["industry_freshness"] == "stale"


def test_generate_allows_missing_industry_cache_as_downgraded_condition(tmp_path):
    root = make_generation_root(tmp_path)
    for path in (root / "data_cache" / "processed").glob("eastmoney_industry_rotation_*.json"):
        path.unlink()
    _, client, service = make_service(root)
    now = datetime(2026, 6, 22, 9, 35, 12, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = service.generate("report-model", now=now)

    assert client.calls
    markdown = Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert "行业轮换 | 数据缺失/降级" in markdown
    assert result["structured"]["industry_freshness"] == "missing"


def test_premarket_analysis_consumes_sealed_snapshot_without_cache_read(tmp_path):
    root = make_generation_root(tmp_path)
    db, client, service = make_service(root)
    run = db.create_research_run(
        module="premarket",
        subject={"target_date": "2026-07-07"},
        request_payload={"research_mode": "standard"},
    )
    snapshot = db.create_data_snapshot(
        run_id=run["id"], module="premarket", subject=run["subject"], analysis_cutoff="2026-07-06T16:30:00+08:00"
    )
    payloads = {
        "premarket.indexes": {"date": "2026-07-06", "data_as_of": "2026-07-06", "coverage": 1.0, "indexes": [{"name": "创业板指", "pct_change": 2.52}]},
        "premarket.industry_rotation": {"date": "2026-07-06", "data_as_of": "2026-07-06", "coverage": 1.0, "ranking": [{"industry": "半导体", "rank": 1}]},
        "premarket.overseas": {"date": "2026-07-06", "coverage": 0.5, "items": [{"entity": "纳斯达克", "changes": ["1.2%"]}]},
        "premarket.geopolitics": {"date": "2026-07-06", "status": "loaded", "news": [{"title": "国际谈判进展"}]},
    }
    for key, payload in payloads.items():
        db.save_snapshot_item(snapshot["id"], {
            "requirement_key": key,
            "data_type": key,
            "entity_type": "premarket",
            "entity_id": "2026-07-07",
            "provider": "eastmoney_research",
            "original_source": "东方财富",
            "fetched_at": "2026-07-06T16:30:00+08:00",
            "data_cutoff": "2026-07-06T16:30:00+08:00",
            "status": "loaded",
            "primary_source_verified": "不适用",
            "normalized_payload": payload,
        })
    snapshot = db.seal_data_snapshot(snapshot["id"])
    service._market_json = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("不得读取旧缓存"))
    now = datetime(2026, 7, 6, 16, 31, tzinfo=ZoneInfo("Asia/Shanghai"))

    result = service.generate_from_snapshot("report-model", snapshot, now=now)

    assert client.calls
    assert result["snapshot_id"] == snapshot["id"]
    assert result["structured"]["snapshot_id"] == snapshot["id"]
    markdown = Path(result["markdown_path"]).read_text(encoding="utf-8")
    assert f"快照编号：`{snapshot['id']}`" in markdown
    assert "| 数据类型 | 原始数据源 | 获取时间 | 数据截止日 | 状态 |" in markdown


def test_premarket_snapshot_model_input_excludes_huge_raw_batches(tmp_path):
    root = make_generation_root(tmp_path)
    db, client, service = make_service(root)
    run = db.create_research_run(
        module="premarket",
        subject={"target_date": "2026-07-07"},
        request_payload={"research_mode": "standard"},
    )
    snapshot = db.create_data_snapshot(
        run_id=run["id"], module="premarket", subject=run["subject"], analysis_cutoff="2026-07-06T16:30:00+08:00"
    )
    huge_raw = {"raw_batches": [{"payload": "RAW_SENTINEL_" + ("x" * 80_000)}]}
    payloads = {
        "premarket.indexes": {"date": "2026-07-06", "coverage": 1.0, "indexes": [{"name": "创业板指", "pct_change": 2.52}], "raw": huge_raw},
        "premarket.industry_rotation": {"date": "2026-07-06", "coverage": 1.0, "ranking": [{"industry": "半导体", "rank": 1}], **huge_raw},
        "premarket.overseas": {"date": "2026-07-06", "coverage": 0.5, "items": [{"entity": "纳斯达克", "changes": ["1.2%"]}], **huge_raw},
        "premarket.geopolitics": {"date": "2026-07-06", "query": "国际政治新闻", "response": {"raw": "RAW_SENTINEL_" + ("y" * 80_000)}, "news": [{"title": "国际谈判进展"}]},
    }
    for key, payload in payloads.items():
        db.save_snapshot_item(snapshot["id"], {
            "requirement_key": key,
            "data_type": key,
            "entity_type": "premarket",
            "entity_id": "2026-07-07",
            "provider": "eastmoney_research",
            "original_source": "东方财富",
            "fetched_at": "2026-07-06T16:30:00+08:00",
            "data_cutoff": "2026-07-06T16:30:00+08:00",
            "status": "loaded",
            "primary_source_verified": "不适用",
            "normalized_payload": payload,
        })
    snapshot = db.seal_data_snapshot(snapshot["id"])

    service.generate_from_snapshot("report-model", snapshot, now=datetime(2026, 7, 6, 16, 31, tzinfo=ZoneInfo("Asia/Shanghai")))

    system_content = client.calls[-1][0]["content"]
    assert "RAW_SENTINEL" not in system_content
    assert len(system_content) < 80_000
    assert "创业板指" in system_content
    assert "半导体" in system_content
    assert "国际谈判进展" in system_content


def test_delete_moves_report_pair_to_trash_and_removes_record(tmp_path):
    root = make_generation_root(tmp_path)
    db, _, service = make_service(root)
    now = datetime(2026, 6, 22, 9, 35, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    report = service.generate("report-model", now=now)

    result = service.delete(report["id"], now=now)

    assert result["deleted"] is True
    assert db.get_report(report["id"]) is None
    assert not Path(report["markdown_path"]).exists()
    assert not Path(report["json_path"]).exists()
    assert len(list((root / "reports" / ".trash").rglob("*.md"))) == 1
    assert len(list((root / "reports" / ".trash").rglob("*.json"))) == 1


def test_delete_refuses_report_outside_project_reports_root(tmp_path):
    root = make_generation_root(tmp_path)
    db, _, service = make_service(root)
    external = tmp_path.parent / "external-report.md"
    external.write_text("# 外部文件", encoding="utf-8")
    now = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    with db.connection() as conn:
        cursor = conn.execute(
            """INSERT INTO reports
               (report_date,frequency,title,markdown_path,markdown_content,source,generated_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("2026-06-22", "daily", "外部报告", str(external), "# 外部文件", "test", now, now, now),
        )
        report_id = int(cursor.lastrowid)

    with pytest.raises(ValueError, match="项目 reports 目录"):
        service.delete(report_id)

    assert external.exists()
    assert db.get_report(report_id) is not None
