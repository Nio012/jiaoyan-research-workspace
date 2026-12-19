from advisor.web.multi_source import MultiSourceResearchProvider
from advisor.web.information_collection import DataRequirement
from advisor.connectors.research_mcp import ResearchMCP, MCPError
import pytest

class Base:
    def fetch(self, *args, **kwargs):
        return {"status": "loaded", "payload": {"quote": {"status": "loaded", "data": {"price": 10}}}, "original_source": "AStockData"}

class Client:
    def __init__(self, config): pass
    def call(self, name, arguments):
        assert arguments["thscodes"] == "300308.SZ"
        return {"price": 11}


def test_sources_preserve_conflicts_and_provenance():
    provider = MultiSourceResearchProvider(Base(), {"fuyao-a-share": {}}, Client)
    req = DataRequirement("stock.market", "行情", "a_stock_data", "stock", "market_and_valuation")
    result = provider.fetch(req, subject={"stock_code": "300308.SZ"}, mode="unified", focus="private concern")
    assert result["payload"]["quote"]["data"]["price"] == 10
    supplemental = result["payload"]["tonghuashun_get_a_share_prices_snapshot"]
    assert supplemental["data"]["price"] == 11
    assert supplemental["provenance"]["source"] == "同花顺 MCP"


def test_disabled_miaoxiang_is_visible_without_call():
    provider = MultiSourceResearchProvider(Base(), {"miaoxiang": {"disabled": True}}, Client)
    req = DataRequirement("stock.market", "行情", "a_stock_data", "stock", "market_and_valuation")
    result = provider.fetch(req, subject={}, mode="unified", focus="")
    assert "停用" in result["validation_warnings"][0]


def test_mcp_error_is_not_usable_evidence():
    client = ResearchMCP({})
    client.ready = True
    client._request = lambda *a: {"isError": True, "content": [{"text": "secret"}]}
    with pytest.raises(MCPError, match="工具执行失败"):
        client.call("query", {})


def test_tonghuashun_quote_selected_and_original_preserved():
    class QuoteClient(Client):
        def call(self, name, arguments):
            return {"data": {"item": [{"thscode": "300308.SZ", "last_price": 11, "price_change_ratio_pct": 2}], "timestamp": 123}}
    provider = MultiSourceResearchProvider(Base(), {"fuyao-a-share": {}}, QuoteClient)
    req = DataRequirement("stock.market", "行情", "a_stock_data", "stock", "market_and_valuation")
    result = provider.fetch(req, subject={"stock_code": "300308.SZ"}, mode="unified", focus="")
    assert result["payload"]["quote"]["data"]["price"] == 11
    assert result["payload"]["astock_quote"]["data"]["price"] == 10
