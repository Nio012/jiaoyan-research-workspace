from datetime import date

from advisor.connectors.mock_connector import mock_fundamentals, mock_ohlcv
from advisor.connectors.eastmoney_connector import EastmoneyConnector
from advisor.connectors.tonghuashun_connector import TonghuashunConnector
from advisor.data.validators import validate_ohlcv


def test_mock_is_deterministic_and_valid():
    a = mock_ohlcv("300750.SZ", date(2026, 6, 22))
    b = mock_ohlcv("300750.SZ", date(2026, 6, 22))
    assert a.equals(b)
    assert len(validate_ohlcv(a)) == 320
    assert mock_fundamentals("300750.SZ") == mock_fundamentals("300750.SZ")


def test_optional_api_connectors_do_not_guess_credentials(monkeypatch):
    for key in ("EASTMONEY_API_KEY", "EASTMONEY_API_BASE_URL", "THS_API_KEY", "THS_API_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    assert not EastmoneyConnector().configured
    assert not TonghuashunConnector().configured


def test_eastmoney_tool_payload_does_not_contain_credentials(monkeypatch):
    monkeypatch.setenv("EASTMONEY_API_KEY", "test-secret")
    connector = EastmoneyConnector()
    context = connector._tool_context()
    assert "test-secret" not in str(context)
    assert context["callId"].startswith("call_")
