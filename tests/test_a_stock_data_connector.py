from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from advisor.connectors import a_stock_data_connector


def test_a_stock_data_connector_module_exists():
    assert importlib.util.find_spec("advisor.connectors.a_stock_data_connector") is not None


class FakeResponse:
    def __init__(self, *, payload=None, text="", content=b"", status_code=200):
        self._payload = payload
        self.text = text
        self.content = content or text.encode("utf-8")
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _tencent_payload() -> str:
    values = [""] * 88
    values[1] = "中石科技"
    values[2] = "300684"
    values[3] = "58.26"
    values[4] = "61.00"
    values[5] = "60.10"
    values[31] = "-2.74"
    values[32] = "-4.49"
    values[33] = "60.30"
    values[34] = "57.80"
    values[37] = "87219.43"
    values[38] = "7.18"
    values[39] = "51.08"
    values[44] = "174.50"
    values[45] = "139.20"
    values[46] = "8.68"
    return f'v_sz300684="{"~".join(values)}";'


class FakeSession:
    def get(self, url, *, params=None, headers=None, timeout=None):
        if "qt.gtimg.cn" in url:
            return FakeResponse(text=_tencent_payload())
        if "CompanyFinanceService.getFinanceReport2022" in url:
            statement = {"lrb": "营业收入", "fzb": "资产总计", "llb": "经营活动产生的现金流量净额"}[params["source"]]
            return FakeResponse(payload={
                "result": {"data": {"report_list": {
                    "20260331": {"data": [
                        {"item_title": statement, "item_value": "123456789", "item_tongbi": "18.5"},
                    ]},
                }}},
            })
        if "push2.eastmoney.com/api/qt/stock/get" in url:
            return FakeResponse(payload={"data": {
                "f57": "300684", "f58": "中石科技", "f127": "消费电子",
                "f84": 299000000, "f85": 239000000, "f116": 17450000000,
                "f117": 13920000000, "f189": 20171227, "f43": 58.26,
            }})
        if "reportapi.eastmoney.com/report/list" in url:
            return FakeResponse(payload={"data": [{
                "title": "液冷与算力需求跟踪", "publishDate": "2026-06-30",
                "orgSName": "测试证券", "emRatingName": "增持",
                "predictThisYearEps": 1.2, "predictNextYearEps": 1.6,
            }], "TotalPage": 1})
        if "basic.10jqka.com.cn" in url:
            return FakeResponse(text="""
                <table><thead><tr><th>年度</th><th>预测机构数</th><th>每股收益均值</th></tr></thead>
                <tbody><tr><td>2026</td><td>12</td><td>1.20</td></tr><tr><td>2027</td><td>10</td><td>1.60</td></tr></tbody></table>
            """)
        if "push2.eastmoney.com/api/qt/slist/get" in url:
            return FakeResponse(payload={"data": {"diff": {"0": {
                "f14": "液冷服务器", "f12": "BK1234", "f3": 2.1, "f128": "中石科技",
            }}}})
        if "push2.eastmoney.com/api/qt/stock/fflow/kline/get" in url:
            return FakeResponse(payload={"data": {"klines": ["2026-07-06 15:00,100,20,30,40,50"]}})
        if "push2his.eastmoney.com/api/qt/stock/fflow/daykline/get" in url:
            return FakeResponse(payload={"data": {"klines": ["2026-07-03,1000,200,300,400,500,0"]}})
        if "datacenter-web.eastmoney.com/api/data/v1/get" in url:
            rows = {
                "RPT_DAILYBILLBOARD_DETAILSNEW": [{
                    "TRADE_DATE": "2026-07-03", "EXPLANATION": "日涨幅偏离值达7%",
                    "BILLBOARD_NET_AMT": 12000000, "TURNOVERRATE": 8.5,
                }],
                "RPT_BILLBOARD_DAILYDETAILSBUY": [{
                    "OPERATEDEPT_NAME": "机构专用", "OPERATEDEPT_CODE": "0",
                    "BUY": 5000000, "SELL": 1000000, "NET": 4000000,
                }],
                "RPT_BILLBOARD_DAILYDETAILSSELL": [{
                    "OPERATEDEPT_NAME": "测试营业部", "OPERATEDEPT_CODE": "1",
                    "BUY": 500000, "SELL": 2000000, "NET": -1500000,
                }],
                "RPT_LIFT_STAGE": [{
                    "FREE_DATE": "2026-09-01", "LIMITED_STOCK_TYPE": "定向增发",
                    "FREE_SHARES_NUM": 1000000, "FREE_RATIO": 0.5,
                }],
                "RPTA_WEB_RZRQ_GGMX": [{
                    "DATE": "2026-07-03", "RZYE": 100000000, "RZMRE": 10000000,
                    "RZCHE": 8000000, "RQYE": 1000000, "RQMCL": 10000,
                    "RQCHL": 9000, "RZRQYE": 101000000,
                }],
                "RPT_DATA_BLOCKTRADE": [{
                    "TRADE_DATE": "2026-06-30", "DEAL_PRICE": 58.0, "CLOSE_PRICE": 58.26,
                    "DEAL_VOLUME": 100000, "DEAL_AMT": 5800000,
                    "BUYER_NAME": "买方营业部", "SELLER_NAME": "卖方营业部",
                }],
                "RPT_HOLDERNUMLATEST": [{
                    "END_DATE": "2026-06-30", "HOLDER_NUM": 30000,
                    "HOLDER_NUM_CHANGE": -1000, "HOLDER_NUM_RATIO": -3.2, "AVG_FREE_SHARES": 8000,
                }],
                "RPT_SHAREBONUS_DET": [{
                    "EX_DIVIDEND_DATE": "2026-06-20", "PRETAX_BONUS_RMB": 0.2,
                    "TRANSFER_RATIO": 0, "BONUS_RATIO": 0, "ASSIGN_PROGRESS": "实施",
                }],
            }.get(params["reportName"], [])
            return FakeResponse(payload={"result": {"data": rows}})
        if "szse_stock.json" in url:
            return FakeResponse(payload={"stockList": [{"code": "300684", "orgId": "9900031234"}]})
        if "static.cninfo.com.cn/finalpage/2026-04-25/annual2025.PDF" in url:
            return FakeResponse(content=b"%PDF-annual-demo")
        if "static.cninfo.com.cn/finalpage/2026-04-25/q12026.PDF" in url:
            return FakeResponse(content=b"%PDF-q1-demo")
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, *, data=None, headers=None, timeout=None):
        assert "hisAnnouncement/query" in url
        assert data["stock"] == "300684,9900031234"
        searchkey = data.get("searchkey") or ""
        if searchkey == "年度报告":
            return FakeResponse(payload={"announcements": [{
                "announcementTitle": "2025年年度报告",
                "announcementTypeName": "年度报告",
                "announcementTime": 1777507200000,
                "announcementId": "annual2025",
                "adjunctUrl": "finalpage/2026-04-25/annual2025.PDF",
            }]})
        if "季度" in searchkey:
            return FakeResponse(payload={"announcements": [{
                "announcementTitle": "2026年第一季度报告",
                "announcementTypeName": "一季度报告",
                "announcementTime": 1777507200000,
                "announcementId": "q12026",
                "adjunctUrl": "finalpage/2026-04-25/q12026.PDF",
            }]})
        return FakeResponse(payload={"announcements": [{
            "announcementTitle": f"普通公告{index}",
            "announcementTypeName": "临时公告",
            "announcementTime": 1777507200000,
            "announcementId": f"normal{index}",
        } for index in range(30)]})


def test_fetch_stock_bundle_collects_financials_company_and_announcements(tmp_path: Path):
    worker_calls = []
    pdf_extract_calls = []

    def worker_runner(code: str):
        worker_calls.append(code)
        return {
            "status": "loaded",
            "finance": {"eps": 0.62, "roe": 7.8, "profit": 186000000, "income": 512000000},
            "f10": {"公司概况": "主营导热材料与电磁屏蔽材料。", "财务分析": "盈利能力改善。"},
            "data_date": "2026-03-31",
        }

    def process_runner(args, **kwargs):
        pdf_extract_calls.append(args)
        source = Path(args[-1])
        target = source.with_suffix(".txt")
        target.write_text(
            f"{source.name} 提取文本：年度报告和第一季度报告正文，包含收入、利润、现金流与风险因素。\n"
            "营业收入 100 120 140\n净利润 20 25 30\n经营活动产生的现金流量净额 5 8 13\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    connector = a_stock_data_connector.AStockDataConnector(
        cache_root=tmp_path / "cache",
        session=FakeSession(),
        worker_runner=worker_runner,
        process_runner=process_runner,
        eastmoney_min_interval=0,
    )

    bundle = connector.fetch_stock_bundle("300684.SZ", "中石科技", "standard")

    assert worker_calls == ["300684"]
    assert bundle["status"] == "loaded"
    assert bundle["market"]["tencent_quote"]["data"]["day_change_pct"] == -4.49
    assert bundle["financial"]["mootdx_finance"]["data"]["eps"] == 0.62
    assert bundle["financial"]["income_statement"]["data"][0]["营业收入"] == "123456789"
    assert bundle["financial"]["balance_sheet"]["data"][0]["资产总计"] == "123456789"
    assert bundle["financial"]["cash_flow_statement"]["data"][0]["经营活动产生的现金流量净额"] == "123456789"
    assert bundle["business"]["company_info"]["data"]["industry"] == "消费电子"
    assert bundle["business"]["f10"]["data"]["公司概况"].startswith("主营导热")
    announcement_titles = [item["title"] for item in bundle["announcements"]["cninfo"]["data"]]
    assert "2025年年度报告" in announcement_titles
    assert "2026年第一季度报告" in announcement_titles
    annual = next(item for item in bundle["announcements"]["cninfo"]["data"] if item["title"] == "2025年年度报告")
    assert annual["pdf_url"] == "https://static.cninfo.com.cn/finalpage/2026-04-25/annual2025.PDF"
    assert annual["download_status"] == "extracted"
    assert Path(annual["text_path"]).is_file()
    assert "年度报告和第一季度报告正文" in Path(annual["text_path"]).read_text(encoding="utf-8")
    assert Path(annual["table_path"]).is_file()
    assert "营业收入" in Path(annual["table_path"]).read_text(encoding="utf-8")
    q1 = next(item for item in bundle["announcements"]["cninfo"]["data"] if item["title"] == "2026年第一季度报告")
    assert q1["download_status"] == "extracted"
    assert len(pdf_extract_calls) == 2
    assert bundle["research_and_expectations"]["eastmoney_reports"]["data"][0]["title"] == "液冷与算力需求跟踪"
    assert bundle["research_and_expectations"]["ths_eps_forecast"]["data"][0]["每股收益均值"] == 1.2
    assert bundle["market_signals"]["concept_blocks"]["data"]["concept_tags"] == ["液冷服务器"]
    assert "fund_flow_minute" not in bundle["market_signals"]
    assert bundle["market_signals"]["fund_flow_history"]["data"][0]["main_net"] == 1000.0
    assert bundle["market_signals"]["dragon_tiger"]["data"]["records"][0]["net_buy_wan"] == 1200.0
    assert bundle["risk_and_capital"]["lockup"]["data"][0]["type"] == "定向增发"
    assert bundle["risk_and_capital"]["margin_trading"]["data"][0]["rzye"] == 100000000
    assert bundle["risk_and_capital"]["holder_count"]["data"][0]["holder_num"] == 30000
    assert bundle["financial"]["income_statement"]["provenance"]["primary_source_verified"] == "否"
    assert bundle["announcements"]["cninfo"]["provenance"]["original_source"] == "巨潮资讯"
    assert bundle["data_gaps"] == []

    cached = json.loads((tmp_path / "cache" / "300684" / "latest.json").read_text(encoding="utf-8"))
    assert cached["stock_code"] == "300684.SZ"
    assert cached["financial"]["income_statement"]["status"] == "loaded"


def test_source_failure_is_recorded_without_discarding_other_sources(tmp_path: Path):
    class SinaFailingSession(FakeSession):
        def get(self, url, *, params=None, headers=None, timeout=None):
            if "CompanyFinanceService.getFinanceReport2022" in url:
                raise TimeoutError("sina timeout")
            return super().get(url, params=params, headers=headers, timeout=timeout)

    connector = a_stock_data_connector.AStockDataConnector(
        cache_root=tmp_path / "cache",
        session=SinaFailingSession(),
        worker_runner=lambda code: {"status": "loaded", "finance": {"eps": 0.62}, "f10": {}},
        eastmoney_min_interval=0,
    )

    bundle = connector.fetch_stock_bundle("300684", "中石科技", "standard")

    assert bundle["market"]["tencent_quote"]["status"] == "loaded"
    assert bundle["financial"]["income_statement"]["status"] == "error"
    assert "sina timeout" in bundle["financial"]["income_statement"]["error"]
    assert any(gap["data_type"] == "利润表" for gap in bundle["data_gaps"])


def test_mootdx_worker_uses_installed_skill_virtualenv(tmp_path: Path):
    codex_home = tmp_path / "codex"
    python = codex_home / "skills" / "a-stock-data" / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    worker_script = tmp_path / "worker.py"
    worker_script.write_text("", encoding="utf-8")
    calls = []

    def process_runner(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"status": "loaded", "finance": {"eps": 0.8}, "f10": {}}),
            stderr="",
        )

    connector = a_stock_data_connector.AStockDataConnector(
        cache_root=tmp_path / "cache",
        session=FakeSession(),
        codex_home=codex_home,
        worker_script=worker_script,
        process_runner=process_runner,
    )

    result = connector._run_mootdx("300684")

    assert result["finance"]["eps"] == 0.8
    assert calls[0][0] == [str(python), str(worker_script), "--code", "300684"]
    assert calls[0][1]["env"]["HOME"].startswith(str(tmp_path / "cache"))
    assert calls[0][1]["timeout"] == 40


def test_mootdx_worker_missing_interpreter_is_explicit_data_gap(tmp_path: Path):
    connector = a_stock_data_connector.AStockDataConnector(
        cache_root=tmp_path / "cache",
        session=FakeSession(),
        codex_home=tmp_path / "missing-codex",
        worker_script=tmp_path / "worker.py",
    )

    with pytest.raises(RuntimeError, match="a-stock-data 隔离 Python 不存在"):
        connector._run_mootdx("300684")
