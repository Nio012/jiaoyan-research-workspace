from __future__ import annotations
from datetime import datetime, timezone
from advisor.connectors.research_mcp import ResearchMCP, discover


class MultiSourceResearchProvider:
    """Preserve original fields and independently archive supplemental MCP evidence."""
    def __init__(self, fallback=None, configs=None, client_factory=ResearchMCP):
        self.fallback = fallback
        self.configs = discover() if configs is None else configs
        self.clients = {k: client_factory(v) for k, v in self.configs.items() if not v.get("disabled")}

    def start_run(self, **kwargs):
        if self.fallback and hasattr(self.fallback, "start_run"):
            self.fallback.start_run(**kwargs)

    def fetch(self, requirement, *, subject, mode, focus):
        try:
            base = self.fallback.fetch(requirement, subject=subject, mode=mode, focus=focus) if self.fallback else {
                "status": "missing", "payload": {}, "error_message": "基础数据接口未配置"}
        except Exception:
            base = {"status": "error", "payload": {}, "error_message": "基础数据接口采集失败"}
        payload = dict(base.get("payload") or {})
        warnings = list(base.get("validation_warnings") or [])
        sources = [base.get("original_source", "")]
        calls = []
        code = str(subject.get("stock_code") or "")
        if code and "fuyao-a-share" in self.clients:
            if requirement.operation == "market_and_valuation":
                calls = [("get_a_share_prices_snapshot", {"thscodes": code}),
                         ("get_a_share_valuations_snapshot", {"thscodes": code})]
            elif requirement.operation == "financial_statements":
                calls = [
                    *[(f"get_a_share_financials_{part}", {"thscode": code, "period": "annual", "limit": 4})
                      for part in ("income_statements", "balance_sheets", "cash_flow_statements")],
                    ("get_a_share_financials_indicators", {"thscode": code, "period": "annual", "limit": 4}),
                ]
        for tool, args in calls:
            key = "tonghuashun_" + tool
            try:
                data = self.clients["fuyao-a-share"].call(tool, args)
                payload[key] = {"status": "loaded", "data": data, "provenance": {
                    "source": "同花顺 MCP", "tool": tool, "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "priority": "外部结构化数据优先；低于同口径用户上传材料"}}
                sources.append("同花顺 MCP")
                if tool == "get_a_share_prices_snapshot":
                    rows = (data.get("data") or {}).get("item") or []
                    row = next((r for r in rows if r.get("thscode") == code), None)
                    if row and isinstance(row.get("last_price"), (int, float)) and row["last_price"] > 0:
                        if "quote" in payload:
                            payload["astock_quote"] = payload["quote"]
                        quote = {"price": row["last_price"], "day_change": row.get("price_change"),
                                 "day_change_pct": row.get("price_change_ratio_pct"),
                                 "volume": row.get("volume"), "turnover": row.get("turnover"),
                                 "source_timestamp": (data.get("data") or {}).get("timestamp")}
                        payload["quote"] = {"status": "loaded", "data": quote,
                            "provenance": payload[key]["provenance"]}
                        base["status"] = "loaded"
                        if base.get("error_message"):
                            warnings.append(base.pop("error_message"))
                elif requirement.operation == "financial_statements":
                    base["status"] = "loaded"
                    if base.get("error_message"):
                        warnings.append(base.pop("error_message"))
            except Exception:
                warnings.append(f"同花顺 MCP {tool} 获取失败")
        if not code and "fuyao-a-share-index" in self.clients:
            op = str(getattr(requirement, "operation", "") or "")
            if any(token in op for token in ("index", "market", "premarket", "macro")):
                try:
                    idx_data = self.clients["fuyao-a-share-index"].call(
                        "get_a_share_index_prices_snapshot",
                        {"thscodes": "000001.SH,399001.SZ,000300.SH,399006.SZ,000688.SH,000852.SH,000015.SH"},
                    )
                    payload["tonghuashun_index_snapshot"] = {
                        "status": "loaded",
                        "data": idx_data,
                        "provenance": {
                            "source": "同花顺指数 MCP",
                            "tool": "get_a_share_index_prices_snapshot",
                            "fetched_at": datetime.now(timezone.utc).isoformat(),
                        },
                    }
                    sources.append("同花顺指数 MCP")
                except Exception:
                    warnings.append("同花顺指数 MCP 快照获取失败")
        mx = self.clients.get("miaoxiang")
        if mx:
            try:
                # Select only query-based read/search tools whose schema is supported.
                candidates = []
                for tool in mx.tools():
                    schema = tool.get("inputSchema", {})
                    props = schema.get("properties", {})
                    if "query" in props and set(schema.get("required", [])) <= {"query"} and any(
                        word in tool.get("name", "").lower() for word in ("search", "query", "news", "data")):
                        candidates.append(tool)
                if not candidates:
                    raise ValueError("没有可用的只读查询工具")
                tool = candidates[0]
                label = code or str(subject.get("chain_name") or subject.get("target_date"))
                data = mx.call(tool["name"], {"query": f"{label} {requirement.data_type}，返回原始来源和数据日期"})
                payload["miaoxiang_evidence"] = {"status": "loaded", "data": data,
                    "provenance": {"source": "妙想 MCP", "tool": tool["name"], "fetched_at": datetime.now(timezone.utc).isoformat()}}
                sources.append("妙想 MCP")
            except Exception:
                warnings.append("妙想 MCP 数据获取失败或工具参数不兼容")
        elif "miaoxiang" in self.configs:
            warnings.append("妙想 MCP 配置已停用，本次未获取")
        if payload:
            base["payload"] = payload
        # Supplemental text cannot make missing typed quote/index data complete.
        base["validation_warnings"] = warnings
        base["original_source"] = "、".join(dict.fromkeys(s for s in sources if s))
        return base
