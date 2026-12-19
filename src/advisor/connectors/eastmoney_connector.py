import os
import uuid
from datetime import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests


class EastmoneyConnector:
    def __init__(self, api_key: str | None = None, base_url: str | None = None, timeout: float | None = None):
        self.base_url = (base_url or os.getenv("EASTMONEY_API_BASE_URL", "https://ai-saas.eastmoney.com")).rstrip("/")
        self.api_key = api_key if api_key is not None else os.getenv("EASTMONEY_API_KEY", "")
        self.key_header = os.getenv("EASTMONEY_API_KEY_HEADER", "em_api_key")
        self.timeout = timeout if timeout is not None else float(os.getenv("ADVISOR_HTTP_TIMEOUT", "15"))

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def get(self, path: str, params: dict | None = None) -> dict:
        if not self.configured:
            raise RuntimeError("东方财富官方 API 地址或 key 未配置")
        response = requests.get(f"{self.base_url}/{path.lstrip('/')}", params=params, headers={self.key_header: self.api_key}, timeout=15)
        response.raise_for_status()
        return response.json()

    def _tool_context(self) -> dict:
        return {
            "callId": f"call_{uuid.uuid4().hex[:8]}",
            "userInfo": {"userId": f"user_{uuid.uuid4().hex[:8]}"},
        }

    def _post_tool(self, path: str, payload: dict) -> dict:
        if not self.configured:
            raise RuntimeError("东方财富 API key 未配置")
        response = requests.post(
            f"{self.base_url}/{path.lstrip('/')}",
            json=payload,
            headers={"Content-Type": "application/json", self.key_header: self.api_key},
            timeout=self.timeout,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("东方财富 API 返回非 JSON 对象")
        return result

    def finance_data(self, query: str) -> dict:
        """Natural-language structured financial data (best for <=5 entities)."""
        return self._post_tool(
            "/proxy/b/mcp/tool/searchData",
            {"query": query, "toolContext": self._tool_context()},
        )

    def macro_data(self, query: str) -> dict:
        return self._post_tool(
            "/proxy/b/mcp/tool/searchMacroData",
            {"query": query, "toolContext": self._tool_context()},
        )

    def screen(self, query: str, select_type: str = "A股") -> dict:
        payload = {"query": query, "selectType": select_type, "toolContext": self._tool_context()}
        return self._post_tool("/proxy/b/mcp/tool/selectSecurity", payload)

    def search_news(self, query: str) -> dict:
        return self._post_tool(
            "/proxy/b/mcp/tool/searchNews",
            {"query": query, "toolContext": self._tool_context()},
        )

    def stock_quote(self, stock_code: str, stock_name: str = "") -> dict:
        """Fetch a point-in-time A-share quote through Eastmoney's finance-data tool."""
        label = f"{stock_name}（{stock_code}）" if stock_name else stock_code
        query = (
            f"查询A股{label}的个股实时行情，字段包含最新价、涨跌额、涨跌幅、成交额、成交量、换手率、"
            "总市值、流通市值、振幅、市盈率、市净率，并返回数据时间或交易日。"
        )
        raw = self.finance_data(query)
        return {
            "source": "eastmoney_api",
            "stock_code": stock_code,
            "stock_name": stock_name,
            "fetched_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
            "raw": raw,
        }

    def index_klines(self, secid: str, beg: str, end: str) -> list[dict]:
        """Fetch daily index K-lines from Eastmoney's public quote endpoint."""
        query = urlencode({
            "secid": secid,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "klt": "101",
            "fqt": "0",
            "beg": beg,
            "end": end,
        })
        response = requests.get(
            f"https://push2his.eastmoney.com/api/qt/stock/kline/get?{query}",
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        result = []
        for line in ((payload.get("data") or {}).get("klines") or []):
            parts = str(line).split(",")
            if len(parts) < 11:
                continue
            result.append({
                "trade_date": parts[0],
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
                "volume": float(parts[5]),
                "amount": float(parts[6]),
                "amplitude": float(parts[7]),
                "pct_change": float(parts[8]),
                "change": float(parts[9]),
                "turnover": float(parts[10]),
            })
        return result

    def industry_moneyflow(self) -> list[dict]:
        return []
