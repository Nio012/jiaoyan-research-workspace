"""Executable data adapter for the installed a-stock-data Skill.

The upstream Skill is a Markdown playbook with embedded endpoint examples rather
than an importable Python package.  This module exposes those endpoints behind a
small, testable interface used by the local research service.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from advisor.document_processing import write_financial_table_candidates


CN_TZ = ZoneInfo("Asia/Shanghai")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def _digits(value: str) -> str:
    match = re.search(r"(\d{6})", str(value or ""))
    if not match:
        raise ValueError("股票代码必须包含 6 位数字")
    return match.group(1)


def _safe_filename(value: str, default: str = "cninfo_document") -> str:
    name = re.sub(r"<[^>]+>", "", str(value or default))
    name = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", name).strip("._")
    return (name or default)[:140]


def _number(value: str) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


class AStockDataConnector:
    """Fetch the company-data subset required by individual-stock research."""

    def __init__(
        self,
        *,
        cache_root: Path,
        session: Any | None = None,
        worker_runner: Callable[[str], dict[str, Any]] | None = None,
        codex_home: Path | None = None,
        worker_script: Path | None = None,
        process_runner: Callable[..., Any] | None = None,
        timeout: int = 15,
        eastmoney_min_interval: float = 1.0,
        cninfo_cache_root: Path | None = None,
        cninfo_download_limit: int = 6,
    ):
        self.cache_root = Path(cache_root)
        self.cninfo_cache_root = Path(cninfo_cache_root) if cninfo_cache_root else self.cache_root.parent / "cninfo"
        self.cninfo_download_limit = max(0, int(cninfo_download_limit))
        self.session = session or requests.Session()
        self.codex_home = Path(codex_home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
        self.worker_script = Path(
            worker_script or (Path(__file__).resolve().parents[3] / "scripts" / "a_stock_data_mootdx_worker.py")
        )
        self.process_runner = process_runner or subprocess.run
        self.worker_runner = worker_runner or self._run_mootdx
        self.timeout = timeout
        self.eastmoney_min_interval = max(0.0, float(eastmoney_min_interval))
        self._eastmoney_last_call = 0.0
        self._eastmoney_lock = threading.Lock()

    def _eastmoney_get(self, url: str, *, params: dict[str, Any], headers: dict[str, str] | None = None):
        with self._eastmoney_lock:
            wait = self.eastmoney_min_interval - (time.monotonic() - self._eastmoney_last_call)
            if wait > 0:
                time.sleep(wait + random.uniform(0.1, 0.5))
            try:
                return self.session.get(
                    url,
                    params=params,
                    headers=headers or {"User-Agent": UA},
                    timeout=self.timeout,
                )
            finally:
                self._eastmoney_last_call = time.monotonic()

    def _eastmoney_datacenter(
        self,
        report_name: str,
        *,
        filter_str: str,
        page_size: int = 30,
        sort_columns: str = "",
        sort_types: str = "-1",
    ) -> list[dict[str, Any]]:
        response = self._eastmoney_get(
            "https://datacenter-web.eastmoney.com/api/data/v1/get",
            params={
                "reportName": report_name,
                "columns": "ALL",
                "filter": filter_str,
                "pageNumber": "1",
                "pageSize": str(page_size),
                "sortColumns": sort_columns,
                "sortTypes": sort_types,
                "source": "WEB",
                "client": "WEB",
            },
        )
        response.raise_for_status()
        return ((response.json().get("result") or {}).get("data") or [])

    def _resolve_mootdx_python(self) -> Path | None:
        env_py = str(os.environ.get("MOOTDX_PYTHON") or "").strip()
        if env_py:
            cand = Path(env_py).expanduser()
            if cand.is_file():
                return cand
        if importlib.util.find_spec("mootdx") is not None:
            return Path(sys.executable)
        codex_py = self.codex_home / "skills" / "a-stock-data" / ".venv" / "bin" / "python"
        if codex_py.is_file():
            return codex_py
        return None

    def _run_mootdx(self, code: str) -> dict[str, Any]:
        python = self._resolve_mootdx_python()
        if not python:
            raise RuntimeError(
                "通达信/mootdx 可选通道未启用（当前环境未安装 mootdx 且未配置 MOOTDX_PYTHON，其余公开行情与财报通道不受影响）"
            )
        if not self.worker_script.is_file():
            raise RuntimeError(f"mootdx worker 脚本不存在：{self.worker_script}")
        worker_home = self.cache_root / "_mootdx_home"
        worker_home.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HOME"] = str(worker_home)
        result = self.process_runner(
            [str(python), str(self.worker_script), "--code", code],
            capture_output=True,
            text=True,
            timeout=40,
            check=False,
            env=env,
        )
        if result.returncode != 0:
            raise RuntimeError(f"mootdx worker 失败：{str(result.stderr).strip()[:500]}")
        lines = [line.strip() for line in str(result.stdout).splitlines() if line.strip()]
        if not lines:
            raise RuntimeError("mootdx worker 未返回 JSON")
        try:
            payload = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"mootdx worker 返回无法解析：{lines[-1][:200]}") from exc
        if payload.get("status") != "loaded":
            raise RuntimeError(str(payload.get("error") or "mootdx worker 返回失败"))
        return payload

    @staticmethod
    def _provenance(
        data_type: str,
        original_source: str,
        fetched_at: str,
        data_cutoff: str = "",
        *,
        secondary_calculation: str = "否",
        primary_source_verified: str = "否",
    ) -> dict[str, str]:
        return {
            "data_type": data_type,
            "original_source": original_source,
            "fetched_at": fetched_at,
            "data_cutoff": data_cutoff or fetched_at,
            "secondary_calculation": secondary_calculation,
            "primary_source_verified": primary_source_verified,
        }

    def _capture(
        self,
        *,
        data_type: str,
        source: str,
        fetched_at: str,
        loader: Callable[[], Any],
        primary_source_verified: str = "否",
    ) -> dict[str, Any]:
        provenance = self._provenance(
            data_type,
            source,
            fetched_at,
            primary_source_verified=primary_source_verified,
        )
        try:
            data = loader()
            if data in (None, [], {}):
                return {"status": "missing", "data": data, "provenance": provenance, "error": "接口返回空值"}
            if isinstance(data, list) and data and isinstance(data[0], dict):
                cutoff = str(data[0].get("报告期") or data[0].get("date") or "")
                if cutoff:
                    provenance["data_cutoff"] = cutoff
            return {"status": "loaded", "data": data, "provenance": provenance, "error": ""}
        except Exception as exc:
            return {"status": "error", "data": None, "provenance": provenance, "error": str(exc)}

    def _tencent_quote(self, code: str) -> dict[str, Any]:
        prefix = "sh" if code.startswith(("6", "9")) else ("bj" if code.startswith(("4", "8")) else "sz")
        response = self.session.get(
            f"https://qt.gtimg.cn/q={prefix}{code}",
            headers={"User-Agent": UA},
            timeout=self.timeout,
        )
        response.raise_for_status()
        values = response.text.split('"')[1].split("~")
        if len(values) < 53:
            raise ValueError("腾讯行情字段不足")
        return {
            "code": code,
            "name": values[1],
            "price": _number(values[3]),
            "last_close": _number(values[4]),
            "open": _number(values[5]),
            "day_change": _number(values[31]),
            "day_change_pct": _number(values[32]),
            "high": _number(values[33]),
            "low": _number(values[34]),
            "amount_wan": _number(values[37]),
            "turnover_pct": _number(values[38]),
            "pe_ttm": _number(values[39]),
            "market_cap_yi": _number(values[44]),
            "float_market_cap_yi": _number(values[45]),
            "pb": _number(values[46]),
        }

    def _sina_statement(self, code: str, report_type: str, num: int = 8) -> list[dict[str, Any]]:
        prefix = "sh" if code.startswith(("6", "9")) else ("bj" if code.startswith(("4", "8")) else "sz")
        response = self.session.get(
            "https://quotes.sina.cn/cn/api/openapi.php/CompanyFinanceService.getFinanceReport2022",
            params={
                "paperCode": f"{prefix}{code}",
                "source": report_type,
                "type": "0",
                "page": "1",
                "num": str(num),
            },
            headers={"User-Agent": UA},
            timeout=self.timeout,
        )
        response.raise_for_status()
        report_list = response.json().get("result", {}).get("data", {}).get("report_list", {}) or {}
        rows: list[dict[str, Any]] = []
        for period in sorted(report_list.keys(), reverse=True)[:num]:
            record: dict[str, Any] = {"报告期": f"{period[:4]}-{period[4:6]}-{period[6:8]}"}
            for item in report_list[period].get("data", []) or []:
                title = item.get("item_title", "")
                if not title or item.get("item_value") is None:
                    continue
                record[title] = item.get("item_value")
                if item.get("item_tongbi") not in (None, ""):
                    record[f"{title}_同比"] = item.get("item_tongbi")
            rows.append(record)
        return rows

    def _eastmoney_company_info(self, code: str) -> dict[str, Any]:
        market = 1 if code.startswith(("6", "9")) else 0
        response = self._eastmoney_get(
            "https://push2.eastmoney.com/api/qt/stock/get",
            params={
                "fltt": "2",
                "invt": "2",
                "fields": "f57,f58,f84,f85,f127,f116,f117,f189,f43",
                "secid": f"{market}.{code}",
            },
            headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"},
        )
        response.raise_for_status()
        data = response.json().get("data") or {}
        return {
            "code": data.get("f57", ""),
            "name": data.get("f58", ""),
            "industry": data.get("f127", ""),
            "total_shares": data.get("f84", 0),
            "float_shares": data.get("f85", 0),
            "market_cap": data.get("f116", 0),
            "float_market_cap": data.get("f117", 0),
            "list_date": str(data.get("f189", "")),
            "price": data.get("f43", 0),
        }

    def _eastmoney_reports(self, code: str) -> list[dict[str, Any]]:
        response = self._eastmoney_get(
            "https://reportapi.eastmoney.com/report/list",
            params={
                "industryCode": "*", "pageSize": "50", "industry": "*",
                "rating": "*", "ratingChange": "*", "beginTime": "2024-01-01",
                "endTime": "2030-01-01", "pageNo": "1", "qType": "0", "code": code,
            },
            headers={"User-Agent": UA, "Referer": "https://data.eastmoney.com/"},
        )
        response.raise_for_status()
        rows = []
        for item in response.json().get("data") or []:
            rows.append({
                "title": item.get("title", ""),
                "publish_date": str(item.get("publishDate") or "")[:10],
                "organization": item.get("orgSName", ""),
                "rating": item.get("emRatingName", ""),
                "eps_current": item.get("predictThisYearEps"),
                "eps_next": item.get("predictNextYearEps"),
                "eps_next_two": item.get("predictNextTwoYearEps"),
                "info_code": item.get("infoCode", ""),
            })
        return rows

    def _ths_eps_forecast(self, code: str) -> list[dict[str, Any]]:
        from io import StringIO
        import pandas as pd

        response = self.session.get(
            f"https://basic.10jqka.com.cn/new/{code}/worth.html",
            headers={"User-Agent": UA, "Referer": "https://basic.10jqka.com.cn/"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        tables = pd.read_html(StringIO(response.text))
        for table in tables:
            columns = [str(column) for column in table.columns]
            if any("每股收益" in column or "均值" in column for column in columns):
                return table.to_dict(orient="records")
        return tables[0].to_dict(orient="records") if tables else []

    def _eastmoney_concept_blocks(self, code: str) -> dict[str, Any]:
        market = 1 if code.startswith(("6", "9")) else 0
        response = self._eastmoney_get(
            "https://push2.eastmoney.com/api/qt/slist/get",
            params={
                "fltt": "2", "invt": "2", "secid": f"{market}.{code}", "spt": "3",
                "pi": "0", "pz": "200", "po": "1", "fields": "f12,f14,f3,f128",
            },
            headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"},
        )
        response.raise_for_status()
        diff = (response.json().get("data") or {}).get("diff") or {}
        values = diff.values() if isinstance(diff, dict) else diff
        boards = [{
            "name": item.get("f14", ""), "code": item.get("f12", ""),
            "change_pct": item.get("f3"), "lead_stock": item.get("f128", ""),
        } for item in values]
        return {"total": len(boards), "boards": boards, "concept_tags": [item["name"] for item in boards]}

    def _eastmoney_fund_flow_minute(self, code: str) -> list[dict[str, Any]]:
        market = 1 if code.startswith(("6", "9")) else 0
        response = self._eastmoney_get(
            "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get",
            params={
                "secid": f"{market}.{code}", "klt": "1",
                "fields1": "f1,f2,f3,f7", "fields2": "f51,f52,f53,f54,f55,f56,f57",
            },
            headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"},
        )
        response.raise_for_status()
        rows = []
        for line in (response.json().get("data") or {}).get("klines") or []:
            parts = str(line).split(",")
            if len(parts) >= 6:
                rows.append({
                    "time": parts[0], "main_net": float(parts[1]), "small_net": float(parts[2]),
                    "mid_net": float(parts[3]), "large_net": float(parts[4]), "super_net": float(parts[5]),
                })
        return rows

    def _eastmoney_fund_flow_history(self, code: str) -> list[dict[str, Any]]:
        market = 1 if code.startswith(("6", "9")) else 0
        response = self._eastmoney_get(
            "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
            params={
                "secid": f"{market}.{code}", "fields1": "f1,f2,f3,f7",
                "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65", "lmt": "120",
            },
            headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"},
        )
        response.raise_for_status()
        rows = []
        for line in (response.json().get("data") or {}).get("klines") or []:
            parts = str(line).split(",")
            if len(parts) >= 6:
                number = lambda value: float(value) if value not in {"", "-"} else 0.0
                rows.append({
                    "date": parts[0], "main_net": number(parts[1]), "small_net": number(parts[2]),
                    "mid_net": number(parts[3]), "large_net": number(parts[4]), "super_net": number(parts[5]),
                })
        return rows

    def _dragon_tiger(self, code: str) -> dict[str, Any]:
        end = datetime.now(CN_TZ).date()
        start = end - timedelta(days=30)
        records_raw = self._eastmoney_datacenter(
            "RPT_DAILYBILLBOARD_DETAILSNEW",
            filter_str=f"(TRADE_DATE>='{start.isoformat()}')(TRADE_DATE<='{end.isoformat()}')(SECURITY_CODE=\"{code}\")",
            page_size=50, sort_columns="TRADE_DATE",
        )
        records = [{
            "date": str(item.get("TRADE_DATE") or "")[:10],
            "reason": item.get("EXPLANATION", ""),
            "net_buy_wan": round(float(item.get("BILLBOARD_NET_AMT") or 0) / 10000, 1),
            "turnover_pct": float(item.get("TURNOVERRATE") or 0),
        } for item in records_raw]
        seats = {"buy": [], "sell": []}
        if records:
            latest = records[0]["date"]
            for side, report_name in (
                ("buy", "RPT_BILLBOARD_DAILYDETAILSBUY"),
                ("sell", "RPT_BILLBOARD_DAILYDETAILSSELL"),
            ):
                raw = self._eastmoney_datacenter(
                    report_name,
                    filter_str=f"(TRADE_DATE='{latest}')(SECURITY_CODE=\"{code}\")",
                    page_size=10, sort_columns=side.upper(),
                )
                seats[side] = [{
                    "name": item.get("OPERATEDEPT_NAME", ""),
                    "buy_wan": round(float(item.get("BUY") or 0) / 10000, 1),
                    "sell_wan": round(float(item.get("SELL") or 0) / 10000, 1),
                    "net_wan": round(float(item.get("NET") or 0) / 10000, 1),
                    "institution": str(item.get("OPERATEDEPT_CODE") or "") == "0",
                } for item in raw[:5]]
        return {"records": records, "seats": seats}

    def _lockup(self, code: str) -> list[dict[str, Any]]:
        rows = self._eastmoney_datacenter(
            "RPT_LIFT_STAGE", filter_str=f'(SECURITY_CODE="{code}")',
            page_size=20, sort_columns="FREE_DATE",
        )
        return [{
            "date": str(item.get("FREE_DATE") or "")[:10], "type": item.get("LIMITED_STOCK_TYPE", ""),
            "shares": item.get("FREE_SHARES_NUM", 0), "ratio": item.get("FREE_RATIO", 0),
        } for item in rows]

    def _margin_trading(self, code: str) -> list[dict[str, Any]]:
        rows = self._eastmoney_datacenter(
            "RPTA_WEB_RZRQ_GGMX", filter_str=f'(SCODE="{code}")',
            page_size=30, sort_columns="DATE",
        )
        fields = ("RZYE", "RZMRE", "RZCHE", "RQYE", "RQMCL", "RQCHL", "RZRQYE")
        return [{"date": str(item.get("DATE") or "")[:10], **{field.lower(): item.get(field, 0) for field in fields}} for item in rows]

    def _block_trades(self, code: str) -> list[dict[str, Any]]:
        rows = self._eastmoney_datacenter(
            "RPT_DATA_BLOCKTRADE", filter_str=f'(SECURITY_CODE="{code}")',
            page_size=20, sort_columns="TRADE_DATE",
        )
        return [{
            "date": str(item.get("TRADE_DATE") or "")[:10], "price": item.get("DEAL_PRICE", 0),
            "close": item.get("CLOSE_PRICE", 0), "volume": item.get("DEAL_VOLUME", 0),
            "amount": item.get("DEAL_AMT", 0), "buyer": item.get("BUYER_NAME", ""),
            "seller": item.get("SELLER_NAME", ""),
        } for item in rows]

    def _holder_count(self, code: str) -> list[dict[str, Any]]:
        rows = self._eastmoney_datacenter(
            "RPT_HOLDERNUMLATEST", filter_str=f'(SECURITY_CODE="{code}")',
            page_size=10, sort_columns="END_DATE",
        )
        return [{
            "date": str(item.get("END_DATE") or "")[:10], "holder_num": item.get("HOLDER_NUM", 0),
            "change_num": item.get("HOLDER_NUM_CHANGE", 0), "change_ratio": item.get("HOLDER_NUM_RATIO", 0),
            "avg_shares": item.get("AVG_FREE_SHARES", 0),
        } for item in rows]

    def _dividends(self, code: str) -> list[dict[str, Any]]:
        rows = self._eastmoney_datacenter(
            "RPT_SHAREBONUS_DET", filter_str=f'(SECURITY_CODE="{code}")',
            page_size=20, sort_columns="EX_DIVIDEND_DATE",
        )
        return [{
            "date": str(item.get("EX_DIVIDEND_DATE") or "")[:10], "bonus_rmb": item.get("PRETAX_BONUS_RMB", 0),
            "transfer_ratio": item.get("TRANSFER_RATIO", 0), "bonus_ratio": item.get("BONUS_RATIO", 0),
            "progress": item.get("ASSIGN_PROGRESS", ""),
        } for item in rows]

    def _cninfo_announcements(self, code: str, page_size: int = 80) -> list[dict[str, Any]]:
        mapping_response = self.session.get(
            "http://www.cninfo.com.cn/new/data/szse_stock.json",
            headers={"User-Agent": UA},
            timeout=self.timeout,
        )
        mapping_response.raise_for_status()
        mapping = {item.get("code"): item.get("orgId") for item in mapping_response.json().get("stockList", [])}
        org_id = mapping.get(code)
        if not org_id:
            org_id = f"gssh0{code}" if code.startswith("6") else f"gssz0{code}"

        def query(searchkey: str = "", size: int = page_size) -> list[dict[str, Any]]:
            response = self.session.post(
                "https://www.cninfo.com.cn/new/hisAnnouncement/query",
                data={
                    "stock": f"{code},{org_id}",
                    "tabName": "fulltext",
                    "pageSize": str(size),
                    "pageNum": "1",
                    "column": "",
                    "category": "",
                    "plate": "",
                    "seDate": "",
                    "searchkey": searchkey,
                    "secid": "",
                    "sortName": "",
                    "sortType": "",
                    "isHLtitle": "true",
                },
                headers={
                    "User-Agent": UA,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": "https://www.cninfo.com.cn/new/disclosure",
                    "Origin": "https://www.cninfo.com.cn",
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            return response.json().get("announcements", []) or []

        raw_items: list[dict[str, Any]] = []
        for keyword, size in (("", page_size), ("年度报告", 20), ("第一季度报告", 20), ("季度报告", 20)):
            raw_items.extend(query(keyword, size))

        rows = []
        seen: set[str] = set()
        for item in raw_items:
            announcement_id = str(item.get("announcementId") or "")
            timestamp = item.get("announcementTime")
            date = (
                datetime.fromtimestamp(timestamp / 1000, tz=CN_TZ).date().isoformat()
                if isinstance(timestamp, (int, float))
                else str(timestamp or "")[:10]
            )
            title = item.get("announcementTitle", "")
            dedup_key = announcement_id or f"{date}|{title}"
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            adjunct_url = str(item.get("adjunctUrl") or "")
            pdf_url = f"https://static.cninfo.com.cn/{adjunct_url.lstrip('/')}" if adjunct_url else ""
            rows.append({
                "title": title,
                "type": item.get("announcementTypeName", ""),
                "date": date,
                "announcement_id": announcement_id,
                "url": f"https://www.cninfo.com.cn/new/disclosure/detail?annoId={announcement_id}",
                "pdf_url": pdf_url,
            })
        rows.sort(key=lambda row: str(row.get("date") or ""), reverse=True)
        downloaded = 0
        for row in rows:
            if downloaded >= self.cninfo_download_limit:
                if self._should_download_cninfo_document(row):
                    row["download_status"] = "skipped_limit"
                continue
            if not self._should_download_cninfo_document(row):
                continue
            row.update(self._download_cninfo_document(code, row))
            downloaded += 1
        return rows

    @staticmethod
    def _should_download_cninfo_document(row: dict[str, Any]) -> bool:
        title = re.sub(r"<[^>]+>", "", str(row.get("title") or ""))
        doc_type = str(row.get("type") or "")
        if not row.get("pdf_url"):
            return False
        if any(word in title for word in ("摘要", "英文版", "取消", "已取消")):
            return False
        regular_report = any(word in title for word in ("年度报告", "第一季度报告", "季度报告"))
        regular_type = any(word in doc_type for word in ("年度报告", "一季度报告", "季度报告"))
        return regular_report or regular_type

    def _download_cninfo_document(self, code: str, row: dict[str, Any]) -> dict[str, Any]:
        title = re.sub(r"<[^>]+>", "", str(row.get("title") or "巨潮公告"))
        pdf_url = str(row.get("pdf_url") or "")
        date = str(row.get("date") or datetime.now(CN_TZ).date().isoformat())
        announcement_id = str(row.get("announcement_id") or "")
        folder = self.cninfo_cache_root / code
        download_folder = folder / "_downloads"
        download_folder.mkdir(parents=True, exist_ok=True)
        stem = _safe_filename("_".join(part for part in (date, announcement_id, title) if part))
        pdf_path = download_folder / f"{stem}.pdf"
        text_path = folder / f"{stem}.txt"
        result: dict[str, Any] = {
            "download_status": "pending",
            "document_path": str(pdf_path),
            "text_path": str(text_path),
            "extracted_chars": 0,
            "primary_source_verified": "否",
        }
        try:
            if text_path.is_file() and text_path.stat().st_size > 0:
                text = text_path.read_text(encoding="utf-8", errors="ignore")
                result.update({
                    "download_status": "extracted",
                    "extracted_chars": len(text),
                    "text_excerpt": text[:500],
                    "primary_source_verified": "是",
                })
                return result
            if not pdf_path.is_file():
                response = self.session.get(
                    pdf_url,
                    headers={"User-Agent": UA, "Referer": "https://www.cninfo.com.cn/new/disclosure"},
                    timeout=max(self.timeout, 20),
                )
                response.raise_for_status()
                pdf_path.write_bytes(response.content or b"")
            if not pdf_path.is_file() or pdf_path.stat().st_size == 0:
                raise RuntimeError("PDF 文件为空")
            pdf_tool = shutil.which("pdftotext") or "pdftotext"
            extraction = self.process_runner(
                [pdf_tool, "-layout", str(pdf_path), str(text_path)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if getattr(extraction, "returncode", 1) != 0:
                raise RuntimeError(str(getattr(extraction, "stderr", "") or "pdftotext 提取失败").strip()[:300])
            text = text_path.read_text(encoding="utf-8", errors="ignore").strip() if text_path.is_file() else ""
            if not text:
                raise RuntimeError("PDF 已下载，但未提取到可分析文本")
            header = "\n".join([
                f"标题：{title}",
                f"股票：{code}",
                f"来源：巨潮资讯",
                f"原始 PDF：{pdf_url}",
                f"下载时间：{datetime.now(CN_TZ).isoformat(timespec='seconds')}",
                "",
            ])
            text_path.write_text(header + text, encoding="utf-8")
            table_result = write_financial_table_candidates(text_path, source_title=title, source_file=pdf_path.name)
            result.update({
                "download_status": "extracted",
                "extracted_chars": len(text),
                "text_excerpt": text[:500],
                "table_path": table_result.get("table_path"),
                "table_status": table_result.get("status"),
                "table_line_count": table_result.get("line_count", 0),
                "primary_source_verified": "是",
            })
        except Exception as exc:
            result.update({
                "download_status": "error",
                "download_error": str(exc),
            })
        return result

    def _cache(self, code: str, bundle: dict[str, Any]) -> None:
        folder = self.cache_root / code
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "latest.json"
        temporary = folder / "latest.json.tmp"
        temporary.write_text(json.dumps(bundle, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        temporary.replace(target)

    def fetch_stock_bundle(self, stock_code: str, stock_name: str, research_mode: str) -> dict[str, Any]:
        code = _digits(stock_code)
        now = datetime.now(CN_TZ).isoformat(timespec="seconds")
        tencent = self._capture(
            data_type="实时行情与估值",
            source="腾讯财经",
            fetched_at=now,
            loader=lambda: self._tencent_quote(code),
        )
        income = self._capture(
            data_type="利润表",
            source="新浪财经",
            fetched_at=now,
            loader=lambda: self._sina_statement(code, "lrb"),
        )
        balance = self._capture(
            data_type="资产负债表",
            source="新浪财经",
            fetched_at=now,
            loader=lambda: self._sina_statement(code, "fzb"),
        )
        cash_flow = self._capture(
            data_type="现金流量表",
            source="新浪财经",
            fetched_at=now,
            loader=lambda: self._sina_statement(code, "llb"),
        )
        company = self._capture(
            data_type="公司基本资料",
            source="东方财富",
            fetched_at=now,
            loader=lambda: self._eastmoney_company_info(code),
        )
        announcements = self._capture(
            data_type="公司公告",
            source="巨潮资讯",
            fetched_at=now,
            loader=lambda: self._cninfo_announcements(code),
        )
        worker = self._capture(
            data_type="通达信财务与F10",
            source="通达信/mootdx",
            fetched_at=now,
            loader=lambda: self.worker_runner(code),
        )
        reports = self._capture(
            data_type="个股研报与盈利预测", source="东方财富研报", fetched_at=now,
            loader=lambda: self._eastmoney_reports(code),
        )
        consensus = self._capture(
            data_type="机构一致预期EPS", source="同花顺", fetched_at=now,
            loader=lambda: self._ths_eps_forecast(code),
        )
        concept_blocks = self._capture(
            data_type="题材与概念板块", source="东方财富", fetched_at=now,
            loader=lambda: self._eastmoney_concept_blocks(code),
        )
        fund_flow_history = self._capture(
            data_type="近120日资金流", source="东方财富", fetched_at=now,
            loader=lambda: self._eastmoney_fund_flow_history(code),
        )
        dragon_tiger = self._capture(
            data_type="龙虎榜与席位", source="东方财富", fetched_at=now,
            loader=lambda: self._dragon_tiger(code),
        )
        lockup = self._capture(
            data_type="限售解禁", source="东方财富", fetched_at=now,
            loader=lambda: self._lockup(code),
        )
        margin = self._capture(
            data_type="融资融券", source="东方财富", fetched_at=now,
            loader=lambda: self._margin_trading(code),
        )
        block_trades = self._capture(
            data_type="大宗交易", source="东方财富", fetched_at=now,
            loader=lambda: self._block_trades(code),
        )
        holder_count = self._capture(
            data_type="股东户数", source="东方财富", fetched_at=now,
            loader=lambda: self._holder_count(code),
        )
        dividends = self._capture(
            data_type="分红送转", source="东方财富", fetched_at=now,
            loader=lambda: self._dividends(code),
        )
        worker_payload = worker.get("data") if worker.get("status") == "loaded" else {}
        worker_payload = worker_payload if isinstance(worker_payload, dict) else {}
        finance = {
            "status": worker.get("status"),
            "data": worker_payload.get("finance") if worker.get("status") == "loaded" else None,
            "provenance": self._provenance(
                "财务快照",
                "通达信/mootdx",
                now,
                str(worker_payload.get("data_date") or now),
            ),
            "error": worker.get("error", ""),
        }
        if finance["status"] == "loaded" and finance["data"] in (None, {}, []):
            finance.update(status="missing", error="mootdx 财务快照为空")
        f10 = {
            "status": worker.get("status"),
            "data": worker_payload.get("f10") if worker.get("status") == "loaded" else None,
            "provenance": self._provenance("公司F10资料", "通达信/mootdx", now),
            "error": worker.get("error", ""),
        }
        if f10["status"] == "loaded" and f10["data"] in (None, {}, []):
            f10.update(status="missing", error="mootdx F10 为空")

        sections = {
            "market": {"tencent_quote": tencent},
            "financial": {
                "mootdx_finance": finance,
                "income_statement": income,
                "balance_sheet": balance,
                "cash_flow_statement": cash_flow,
            },
            "business": {"company_info": company, "f10": f10},
            "announcements": {"cninfo": announcements},
            "research_and_expectations": {
                "eastmoney_reports": reports,
                "ths_eps_forecast": consensus,
            },
            "market_signals": {
                "concept_blocks": concept_blocks,
                "fund_flow_history": fund_flow_history,
                "dragon_tiger": dragon_tiger,
            },
            "risk_and_capital": {
                "lockup": lockup,
                "margin_trading": margin,
                "block_trades": block_trades,
                "holder_count": holder_count,
                "dividends": dividends,
            },
        }
        gaps: list[dict[str, str]] = []
        for group in sections.values():
            for item in group.values():
                if item.get("status") != "loaded":
                    provenance = item.get("provenance") or {}
                    gaps.append({
                        "data_type": str(provenance.get("data_type") or "未知数据"),
                        "source": str(provenance.get("original_source") or "未知来源"),
                        "status": str(item.get("status") or "missing"),
                        "error": str(item.get("error") or "数据为空"),
                    })
        loaded_count = sum(
            1 for group in sections.values() for item in group.values() if item.get("status") == "loaded"
        )
        bundle = {
            "status": "loaded" if loaded_count and not gaps else ("partial" if loaded_count else "missing"),
            "stock_code": stock_code,
            "stock_name": stock_name,
            "research_mode": research_mode,
            "fetched_at": now,
            **sections,
            "data_gaps": gaps,
        }
        self._cache(code, bundle)
        return bundle
