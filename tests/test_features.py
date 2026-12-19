from datetime import date

from advisor.connectors.mock_connector import mock_ohlcv
from advisor.features.momentum import add_momentum
from advisor.features.technical_rating import technical_rating
from advisor.features.trend import add_trend
from advisor.features.volatility import atr
from advisor.analysis.geopolitical_analysis import extract_geopolitical_events


def test_required_features_are_computed():
    frame = mock_ohlcv("feature-test", date(2026, 6, 22))
    result = add_momentum(add_trend(frame))
    result["atr14"] = atr(result)
    assert all(x in result for x in ["ma20", "ma60", "ma120", "ma250", "return_20d", "return_60d", "return_120d", "rsi14", "macd", "atr14"])
    assert result.iloc[-1]["atr14"] > 0


def test_technical_rating_is_structured():
    frame = mock_ohlcv("rating-test", date(2026, 6, 22))
    rating = technical_rating(frame, frame, frame)
    assert rating["rating"] in {"强趋势", "趋势偏强", "中性偏强", "中性偏弱", "趋势破坏"}
    assert isinstance(rating["risk_flags"], list)


def test_geopolitical_event_requires_verification():
    payload = {"data": [{"title": "美国与伊朗在瑞士启动谈判", "content": "", "date": "2026-06-21", "source": "市值风云", "informationType": "INV_NEWS", "jumpUrl": "https://example.com"}]}
    events = extract_geopolitical_events(payload)
    assert events[0]["id"] == "us_iran_swiss_talks"
    assert events[0]["confidence"] == "中低"
    assert "待官方" in events[0]["verification"]
