"""双温度计历史趋势叠加指数、ETF 涨跌×申赎联动与盘后综合研判增强测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from advisor.connectors.thermometer_history import _compute_series_stats, get_thermometer_history
from advisor.web.db import ResearchDatabase
from advisor.web.decision_overview import (
    _classify_price_flow_regime,
    build_decision_overview,
    synthesize_decision_overview,
)


def test_price_flow_regime_classification() -> None:
    assert "共振上涨" in _classify_price_flow_regime(20.0, 8.5)
    assert "逆势吸筹" in _classify_price_flow_regime(25.0, -6.2)
    assert "逢高派发" in _classify_price_flow_regime(-18.0, 9.1)
    assert "双弱流出" in _classify_price_flow_regime(-15.0, -7.4)
    assert _classify_price_flow_regime(0.0, 1.0) == "量价震荡平衡"


def test_thermometer_history_mock_and_lead_corr(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADVISOR_DATA_MODE", "mock")
    h60 = get_thermometer_history(project_root=tmp_path, days=60, benchmark="sh000300")
    assert h60["days"] == 60
    assert len(h60["dates"]) == 60
    assert len(h60["macro_scores"]) == 60
    assert len(h60["sentiment_scores"]) == 60
    assert len(h60["benchmark_pct"]) == 60
    assert h60["benchmark"]["code"] == "sh000300"
    assert h60["stats"]["macro"]["delta_5d"] is not None
    assert h60["stats"]["sentiment"]["delta_20d"] is not None
    assert h60["stats"]["sentiment"]["corr_same_day"] is not None
    assert h60["stats"]["sentiment"]["corr_lead_20d"] is not None

    # 切换创业板指与 30 天窗口
    h30 = get_thermometer_history(project_root=tmp_path, days=30, benchmark="sz399006")
    assert len(h30["dates"]) == 30
    assert h30["benchmark"]["code"] == "sz399006"
    assert h30["benchmark"]["name"] == "创业板指"

    # 严格验证无未来函数：修改末尾 10 天分数不得影响 30 天之前的 lead 相关性
    scores_a = [40.0 + (i % 15) for i in range(60)]
    closes = [100.0 + i * 0.5 for i in range(60)]
    st_a = _compute_series_stats(scores_a, closes)
    scores_b = list(scores_a)
    for i in range(41, 60):
        scores_b[i] = 95.0
    st_b = _compute_series_stats(scores_b, closes)
    assert st_a["corr_lead_20d"] == st_b["corr_lead_20d"]


def test_overview_and_synthesis_include_close_delta_and_trend(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADVISOR_DATA_MODE", "mock")
    db = ResearchDatabase(tmp_path / "advisor_test.sqlite3")
    profile = db.save_profile(
        {
            "name": "mock-model",
            "provider": "openai_compat",
            "base_url": "https://example.invalid/v1",
            "model": "mock-1",
            "enabled": True,
        }
    )

    ov = build_decision_overview(db, tmp_path, etf_url="http://127.0.0.1:19999", refresh_mode="smart")
    assert "thermometer_history" in ov
    assert "today_close_snapshot" in ov
    assert "broad_etf_snapshot" in ov
    assert len(ov["thermometer_history"]["dates"]) == 60

    captured = {}

    class FakeClient:
        supports_mock_fallback = True

        def complete(self, prof, api_key, messages, **kwargs):
            captured["system"] = messages[0]["content"]
            captured["user"] = messages[1]["content"]
            return "## 1. 今日收盘增量复盘\n测试结论", {"total_tokens": 120}

    secrets = MagicMock()
    secrets.get.return_value = "fake-key"

    saved = synthesize_decision_overview(
        db=db,
        secrets=secrets,
        client=FakeClient(),
        project_root=tmp_path,
        profile_id=profile["id"],
        etf_url="http://127.0.0.1:19999",
    )
    assert saved["id"]
    assert "盘后双轨增量硬纪律" in captured["system"]
    assert "申赎 × 涨跌" in captured["system"]
    assert "today_close_snapshot" in captured["user"]
    assert "thermometer_trend_60d" in captured["user"]
    assert "broad_etf_price_and_flow" in captured["user"]
