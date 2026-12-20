from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.analysis.eastmoney_rotation import load_mapping, parse_industry_tables, score_observation
from advisor.connectors.free_market_data import (
    _http_get_json,
    fetch_free_55_industry_rotation,
    fetch_free_a_share_indexes,
    fetch_free_geopolitical_news,
    fetch_free_industry_chain_bundle,
    fetch_free_overseas_mapping,
    is_valid_eastmoney_api_response,
)
from advisor.web.data_freshness import (
    SHANGHAI,
    batch_file_reusable,
    batch_payload,
    can_reuse_tier1_a_share,
    can_reuse_tier3_overseas,
    can_reuse_tier4_low_freq,
    is_stale_reuse_reason,
    latest_cn_closed_trading_day,
    normalize_refresh_mode,
    shanghai_now,
)
from advisor.web.db import ResearchDatabase
from advisor.web.jobs import A_SHARE_INDEXES, DataJobManager


EARNINGS_ANNOUNCEMENT_KEYWORDS = (
    "年度报告", "年报", "半年度报告", "半年报", "中报", "季度报告", "季报",
    "业绩快报", "业绩预告", "财务报告", "审计报告",
)


def snapshot_items_by_key(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if snapshot.get("status") != "sealed":
        raise ValueError("分析只能读取已封存的数据快照")
    return {str(item.get("requirement_key")): item for item in snapshot.get("items") or []}


def snapshot_provenance_table(snapshot: dict[str, Any]) -> str:
    """Render source metadata deterministically before any model-authored content."""
    items = snapshot_items_by_key(snapshot)

    def cell(value: Any) -> str:
        return str(value if value not in (None, "") else "未标注").replace("|", "｜").replace("\n", " ")

    rows = []
    for key in sorted(items):
        item = items[key]
        status = cell(item.get("status"))
        if item.get("error_message"):
            status = f"{status}：{cell(item['error_message'])}"
        if item.get("validation_warnings"):
            status += "；" + cell("；".join(item["validation_warnings"]))
        rows.append(
            "| " + " | ".join([
                cell(item.get("data_type")),
                cell(item.get("original_source")),
                cell(item.get("fetched_at")),
                cell(item.get("data_cutoff")),
                status,
                "是" if item.get("is_secondary_calculation") else "否",
                cell(item.get("primary_source_verified")),
            ]) + " |"
        )
    return "\n".join([
        "## 数据快照与来源",
        "",
        f"快照编号：`{snapshot.get('id') or '未标注'}`",
        f"分析截止：{snapshot.get('analysis_cutoff') or '未标注'}｜完整度：{float(snapshot.get('completeness') or 0):.1%}",
        "",
        "| 数据类型 | 原始数据源 | 获取时间 | 数据截止日 | 状态 | 是否二次计算 | 是否经一级来源核验 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
        *rows,
    ])


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json_safe(path: Path) -> dict[str, Any]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _safe_slug(text: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", str(text or "item")).strip("_")[:48]
    digest = hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:8]
    return f"{cleaned or 'item'}_{digest}"


def _extract_announcement_titles(section_payload: Any) -> set[str]:
    titles: set[str] = set()
    if not isinstance(section_payload, dict):
        return titles
    rows = []
    cninfo = section_payload.get("cninfo")
    if isinstance(cninfo, dict):
        data = cninfo.get("data")
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict) and isinstance(data.get("announcements"), list):
            rows = data["announcements"]
    for row in rows:
        if isinstance(row, dict):
            title = str(row.get("title") or row.get("announcementTitle") or "").strip()
            if title:
                titles.add(title)
    return titles


def _section_has_loaded_data(payload: Any) -> bool:
    if payload in (None, {}, []):
        return False
    if isinstance(payload, dict):
        children = [
            v for v in payload.values()
            if isinstance(v, dict) and v.get("status") in {"loaded", "missing", "error", "invalid"}
        ]
        if children:
            return any(v.get("status") == "loaded" for v in children)
    return True


@dataclass(frozen=True)
class DataRequirement:
    requirement_key: str
    data_type: str
    provider: str
    entity_type: str
    operation: str
    parameters: dict[str, Any] = field(default_factory=dict)


class RecipeRegistry:
    _RECIPES = {
        "stock": (
            ("stock.market_and_valuation", "行情与估值", "a_stock_data", "market_and_valuation"),
            ("stock.financial_statements", "财务报表与财务快照", "a_stock_data", "financial_statements"),
            ("stock.company_and_f10", "公司资料与F10", "a_stock_data", "company_and_f10"),
            ("stock.announcements", "公司公告与定期报告", "a_stock_data", "announcements"),
            ("stock.research_and_expectations", "研报与一致预期", "a_stock_data", "research_and_expectations"),
            ("stock.market_signals", "题材、资金流与龙虎榜", "a_stock_data", "market_signals"),
            ("stock.risk_and_capital", "解禁、两融、大宗、股东与分红", "a_stock_data", "risk_and_capital"),
        ),
        "industry": (
            ("industry.market", "行业行情、宽度与资金", "eastmoney_research", "industry_market"),
            ("industry.constituents", "行业成分与龙头公司", "eastmoney_research", "industry_constituents"),
            ("industry.reports", "行业研报", "eastmoney_research", "industry_reports"),
            ("industry.news_and_policy", "行业新闻与政策", "eastmoney_research", "industry_news"),
            ("industry.overseas_mapping", "行业海外映射", "eastmoney_research", "industry_overseas"),
        ),
        "premarket": (
            ("premarket.indexes", "A股六大指数", "eastmoney_research", "premarket_indexes"),
            ("premarket.industry_rotation", "55行业轮换", "eastmoney_research", "premarket_industry"),
            ("premarket.overseas", "海外市场映射", "eastmoney_research", "premarket_overseas"),
            ("premarket.geopolitics", "国际政治与政策新闻", "eastmoney_research", "premarket_geopolitics"),
        ),
    }

    def build(self, module: str, subject: dict[str, Any], mode: str) -> tuple[DataRequirement, ...]:
        if module not in self._RECIPES:
            raise ValueError("研究模块仅支持 stock、industry 或 premarket")
        entity_id = str(
            subject.get("stock_code") or subject.get("chain_name") or subject.get("target_date") or "market"
        )
        return tuple(
            DataRequirement(
                requirement_key=key,
                data_type=data_type,
                provider=provider,
                entity_type=module,
                operation=operation,
                parameters={"entity_id": entity_id, "mode": mode},
            )
            for key, data_type, provider, operation in self._RECIPES[module]
        )


class AStockDataProvider:
    _SECTIONS = {
        "market_and_valuation": ("market", "腾讯财经、通达信、东方财富"),
        "financial_statements": ("financial", "新浪财经、通达信/mootdx"),
        "company_and_f10": ("business", "东方财富、通达信/mootdx"),
        "announcements": ("announcements", "巨潮资讯"),
        "research_and_expectations": ("research_and_expectations", "东方财富、同花顺"),
        "market_signals": ("market_signals", "东方财富、同花顺"),
        "risk_and_capital": ("risk_and_capital", "东方财富"),
    }

    def __init__(
        self,
        connector: Any,
        *,
        cache_root: Path | None = None,
        refresh_mode: str = "smart",
        now: datetime | str | None = None,
    ):
        self.connector = connector
        self.cache_root = Path(cache_root) if cache_root else None
        self.refresh_mode = normalize_refresh_mode(refresh_mode)
        self.now = now
        self._bundle: dict[str, Any] | None = None
        self._error = ""
        self._started = False
        self._reused_sections: dict[str, str] = {}

    def _bundle_cache_path(self, code: str) -> Path | None:
        if self.cache_root is None:
            return None
        safe_code = re.sub(r"[^\w.-]+", "_", code or "unknown").upper()
        return self.cache_root / f"{safe_code}_bundle.json"

    def _try_reuse_cached_bundle(self, code: str) -> dict[str, Any] | None:
        path = self._bundle_cache_path(code)
        if path is None or not path.exists() or self.refresh_mode == "force_all":
            return None
        cached = _read_json_safe(path)
        fetched_at = cached.get("fetched_at")
        if not cached or not fetched_at:
            return None
        current = shanghai_now(self.now)

        # Tier 1 check for market & market_signals; Tier 4 check for financials/F10/reports/risk
        t1_ok, t1_reason = can_reuse_tier1_a_share(fetched_at, current, refresh_mode=self.refresh_mode)
        t4_ok, t4_reason = can_reuse_tier4_low_freq(fetched_at, current, refresh_mode=self.refresh_mode, max_age_hours=24.0)
        if not (t1_ok and t4_ok):
            return None
        # Only reuse when core sections actually succeeded (never freeze failed sections)
        for sec in ("market", "financial", "business"):
            if not _section_has_loaded_data(cached.get(sec)):
                return None

        bundle = copy.deepcopy(cached)
        # Tier 0: always refresh announcements if connector exposes _cninfo_announcements
        if hasattr(self.connector, "_cninfo_announcements"):
            try:
                old_titles = _extract_announcement_titles(cached.get("announcements"))
                digits = re.search(r"(\d{6})", code)
                if digits:
                    fresh_rows = self.connector._cninfo_announcements(digits.group(1))
                    new_titles = {
                        str(r.get("title") or r.get("announcementTitle") or "").strip()
                        for r in (fresh_rows or [])
                        if isinstance(r, dict)
                    } - {""}
                    added_titles = new_titles - old_titles
                    has_new_earnings = any(
                        any(kw in title for kw in EARNINGS_ANNOUNCEMENT_KEYWORDS)
                        for title in added_titles
                    )
                    if has_new_earnings:
                        # New periodic report / earnings release detected -> invalidate cached financials!
                        return None
                    bundle["announcements"] = {
                        "cninfo": {
                            "status": "loaded" if fresh_rows else "missing",
                            "data": fresh_rows or [],
                            "error": "",
                            "fetched_at": current.isoformat(timespec="seconds"),
                        }
                    }
                    self._reused_sections["announcements"] = "实时新拉巨潮最新公告（未见新财报，其余分片复用）"
            except Exception:
                # If announcement refresh fails, keep previous cached announcements and continue
                self._reused_sections["announcements"] = "实时公告刷新失败，暂沿用缓存"

        for sec in ("market", "market_signals"):
            self._reused_sections[sec] = t1_reason
        for sec in ("financial", "business", "research_and_expectations", "risk_and_capital"):
            self._reused_sections[sec] = t4_reason
        return bundle

    def start_run(self, *, subject: dict[str, Any], mode: str, focus: str) -> None:
        code = str(subject.get("stock_code") or "")
        name = str(subject.get("stock_name") or code)
        self._bundle = None
        self._error = ""
        self._started = True
        self._reused_sections = {}
        reused = self._try_reuse_cached_bundle(code)
        if reused is not None:
            self._bundle = reused
            return
        try:
            self._bundle = self.connector.fetch_stock_bundle(code, name, mode)
            if isinstance(self._bundle, dict):
                try:
                    from advisor.analysis.stock_quant_anchors import fetch_stock_quant_anchors

                    anchors = fetch_stock_quant_anchors(code)
                    if anchors.get("available"):
                        self._bundle.setdefault("market", {})
                        if isinstance(self._bundle["market"], dict):
                            self._bundle["market"]["quant_anchors"] = anchors
                except Exception:
                    pass
                try:
                    from advisor.analysis.industry_prosperity_and_peers import fetch_peer_comp_matrix

                    peer_comp = fetch_peer_comp_matrix(code, max_peers=5)
                    if peer_comp.get("available"):
                        self._bundle.setdefault("business", {})
                        if isinstance(self._bundle["business"], dict):
                            self._bundle["business"]["peer_comp"] = peer_comp
                except Exception:
                    pass
            cache_path = self._bundle_cache_path(code)
            if cache_path is not None and isinstance(self._bundle, dict) and self._bundle.get("fetched_at"):
                _write_json_atomic(cache_path, self._bundle)
        except Exception as exc:
            self._error = str(exc)

    def fetch(self, requirement: DataRequirement, *, subject: dict[str, Any], mode: str, focus: str) -> dict[str, Any]:
        if not self._started:
            self.start_run(subject=subject, mode=mode, focus=focus)
        section, source = self._SECTIONS[requirement.operation]
        if self._error:
            return {
                "status": "error",
                "original_source": source,
                "primary_source_verified": "否",
                "payload": {},
                "error_message": self._error,
            }
        payload = (self._bundle or {}).get(section)
        children = payload if isinstance(payload, dict) else {}
        child_results = {
            str(name): value for name, value in children.items()
            if isinstance(value, dict) and value.get("status") in {"loaded", "missing", "error", "invalid"}
        }
        loaded_children = [name for name, value in child_results.items() if value.get("status") == "loaded"]
        failed_children = [
            f"{name}：{value.get('error') or value.get('status') or '数据缺失'}"
            for name, value in child_results.items() if value.get("status") != "loaded"
        ]
        if payload in (None, {}, []):
            status = "missing"
            error = f"a-stock-data 未返回 {requirement.data_type}"
        elif child_results and not loaded_children:
            status = "error" if any(value.get("status") == "error" for value in child_results.values()) else "missing"
            error = "；".join(failed_children)
        else:
            status = "loaded"
            error = ""
        reuse_note = self._reused_sections.get(section)
        display_source = f"{source}（{reuse_note}）" if reuse_note else source
        warnings = list(failed_children) if status == "loaded" else []
        if reuse_note and is_stale_reuse_reason(reuse_note):
            warnings.append(f"极速模式陈旧缓存复用：{reuse_note}")
        return {
            "status": status,
            "original_source": display_source,
            "fetched_at": str((self._bundle or {}).get("fetched_at") or ""),
            "data_cutoff": str((self._bundle or {}).get("fetched_at") or ""),
            "primary_source_verified": "否" if section != "market" else "不适用",
            "payload": payload or {},
            "error_message": error,
            "validation_warnings": warnings,
        }


class EastmoneyResearchProvider:
    """Tier-aware multi-channel collector for industry and premarket/overview recipes.

    1. Reuses valid post-close / window-current caches on disk (never reuses failed/quota-exhausted caches).
    2. ALWAYS refreshes Tier 0 real-time news per run.
    3. Automatically falls back to zero-quota multi-channel APIs (Eastmoney public push2/reportapi/search +
       Yahoo Finance) whenever paid Eastmoney Miaoxiang API is unconfigured, errors, or returns status=-1/quota exhausted.
    """

    def __init__(
        self,
        project_root: Any,
        connector: Any = None,
        *,
        refresh_mode: str = "smart",
        now: datetime | str | None = None,
    ):
        self.root = Path(project_root)
        self.connector = connector
        self.refresh_mode = normalize_refresh_mode(refresh_mode)
        self.now = now
        self.jobs = DataJobManager(self.root, None, None)
        self._free_chain_bundles: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _is_usable_payload(resp: Any) -> bool:
        if not isinstance(resp, dict) or not resp:
            return False
        if resp.get("engine") == "free_market_data":
            return bool(resp.get("has_data", True))
        return is_valid_eastmoney_api_response(resp)

    def _get_free_chain_bundle(self, chain: str) -> dict[str, Any]:
        key = str(chain or "").strip()
        if key not in self._free_chain_bundles:
            self._free_chain_bundles[key] = fetch_free_industry_chain_bundle(key, now=self.now)
        return self._free_chain_bundles[key]

    @staticmethod
    def _extract_free_chain_section(bundle: dict[str, Any], operation: str) -> tuple[dict[str, Any], bool, str]:
        mapping = {
            "industry_market": ("market", "东方财富免费板块与龙头实时汇总（零积分）"),
            "industry_constituents": ("constituents", "东方财富实时市值/估值 + F10近3年财务趋势（零积分）"),
            "industry_reports": ("reports", "东方财富近90天券商研报 + 正文精读（零积分）"),
            "industry_news": ("news", "东方财富实时产业新闻 + Pass 2 缺口定向补搜（Tier 0 零积分）"),
            "industry_overseas": ("overseas", "东方财富全球行情直连海外对标（零积分）"),
        }
        sec_key, label = mapping[operation]
        section = dict(bundle.get(sec_key) or {})
        if operation == "industry_market":
            has_data = bool(section.get("primary_board") or section.get("leader_count"))
        elif operation == "industry_constituents":
            has_data = bool(section.get("companies"))
            if has_data and not section.get("quarterly_prosperity"):
                try:
                    from advisor.analysis.industry_prosperity_and_peers import fetch_industry_quarterly_prosperity

                    qp = fetch_industry_quarterly_prosperity(section.get("companies") or [], max_samples=8)
                    if qp.get("available"):
                        section = dict(section)
                        section["quarterly_prosperity"] = qp
                except Exception:
                    pass
        else:
            has_data = bool(section.get("items"))
        payload = {
            "engine": "free_market_data",
            "chain_name": bundle.get("chain_name"),
            "date": section.get("data_as_of") or bundle.get("data_as_of") or bundle.get("date"),
            "data_as_of": section.get("data_as_of") or bundle.get("data_as_of") or bundle.get("date"),
            "fetched_at": bundle.get("fetched_at"),
            "has_data": has_data,
            "data": section,
        }
        return payload, has_data, label

    @staticmethod
    def _extract_source_as_of(response: Any, *, tier: str, now: datetime) -> str:
        """Extract genuine upstream data_as_of date; never forge weekend/holiday fetch date for market data."""
        if isinstance(response, dict):
            for key in ("data_as_of", "trade_date", "date"):
                val = str(response.get(key) or "").strip()[:10]
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
                    return val
            inner = response.get("data")
            if isinstance(inner, dict):
                val = str(inner.get("data_as_of") or "").strip()[:10]
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
                    return val
                items = inner.get("items")
                if isinstance(items, list):
                    dates = [
                        str((it.get("dates") or [None])[0] or it.get("date") or it.get("published_at") or "")[:10]
                        for it in items if isinstance(it, dict)
                    ]
                    valid = [d for d in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
                    if valid:
                        return max(valid)
            tables = EastmoneyResearchProvider._tables(response)
            for tb in tables:
                head = ((tb.get("table") or {}).get("headName")) or []
                if isinstance(head, list) and head:
                    cand = str(head[0]).replace("(日)", "").strip()[:10]
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cand):
                        return cand
        if tier == "tier0":
            return now.date().isoformat()
        return latest_cn_closed_trading_day(now).isoformat()

    @staticmethod
    def _extract_cached_leader_tickers(cached_resp: Any) -> list[str]:
        if not isinstance(cached_resp, dict):
            return []
        companies: list[Any] = []
        if cached_resp.get("engine") == "free_market_data" and isinstance(cached_resp.get("data"), dict):
            companies = cached_resp["data"].get("companies") or []
        elif isinstance(cached_resp.get("structured_leaders"), dict):
            companies = cached_resp["structured_leaders"].get("companies") or []
        out: list[str] = []
        for c in companies[:3]:
            if isinstance(c, dict):
                m = re.search(r"(\d{6})", str(c.get("ticker") or c.get("code") or ""))
                if m:
                    out.append(m.group(1))
        return out

    def _has_new_leader_earnings_announcement(self, tickers: list[str], since_iso: str) -> bool:
        """Check whether any top leader published a periodic/earnings announcement after cached_fetched_at."""
        if not tickers or not since_iso:
            return False
        since_date = str(since_iso)[:10]
        for ticker in tickers[:3]:
            try:
                data = _http_get_json(
                    "https://np-anotice-stock.eastmoney.com/api/security/ann",
                    params={
                        "sr": -1,
                        "page_size": 10,
                        "page_index": 1,
                        "ann_type": "A",
                        "client_source": "web",
                        "stock_list": ticker,
                    },
                    timeout=3.5,
                    bypass_proxy=True,
                )
                for row in ((data.get("data") or {}).get("list")) or []:
                    notice_date = str(row.get("notice_date") or "")[:10]
                    title = str(row.get("title") or "")
                    if notice_date >= since_date and any(kw in title for kw in EARNINGS_ANNOUNCEMENT_KEYWORDS):
                        return True
            except Exception:
                continue
        return False

    @staticmethod
    def _tables(response: dict[str, Any]) -> list[dict[str, Any]]:
        return (((response.get("data") or {}).get("searchDataResultDTO") or {}).get("dataTableDTOList") or [])

    def _result(
        self,
        payload: dict[str, Any],
        *,
        source: str,
        has_data: bool,
        verified: str = "不适用",
        fetched_at: str = "",
        error_message: str = "",
    ) -> dict[str, Any]:
        now_str = fetched_at or shanghai_now(self.now).isoformat(timespec="seconds")
        return {
            "status": "loaded" if has_data else "missing",
            "original_source": source,
            "fetched_at": now_str,
            "data_cutoff": str(payload.get("data_as_of") or payload.get("date") or now_str),
            "primary_source_verified": verified,
            "payload": payload,
            "error_message": "" if has_data else (error_message or "本次接口返回可用记录为空"),
        }

    def _load_or_fetch_batch(self, job_type: str, batch_index: int) -> tuple[dict[str, Any], bool]:
        """Return (batch_payload, reused_flag)."""
        current = shanghai_now(self.now)
        path = self.jobs._batch_path(job_type, batch_index)
        reusable, _reason = batch_file_reusable(path, job_type, current, refresh_mode=self.refresh_mode)
        if reusable:
            cached = batch_payload(path)
            if self._is_usable_payload(cached.get("response")):
                return cached, True
        if self.connector is None:
            return {"requested": [], "response": {}, "fetched_at": current.isoformat(timespec="seconds")}, False
        fetched = self.jobs._fetch_batch(self.connector, job_type, batch_index)
        if self._is_usable_payload(fetched.get("response")):
            self.jobs._write_atomic(path, fetched)
        return fetched, False

    def _premarket_indexes(self) -> dict[str, Any]:
        current = shanghai_now(self.now)
        batch, reused = self._load_or_fetch_batch("indexes", 0)
        try:
            self.jobs._aggregate_indexes(now=current, refresh_mode=self.refresh_mode)
        except Exception:
            pass
        indexes = ((batch.get("response") or {}).get("indexes") or [])
        names = {str(item.get("name")) for item in indexes}
        dates = [str(item.get("trade_date")) for item in indexes if item.get("trade_date")]
        return {
            "date": current.date().isoformat(),
            "data_as_of": max(dates) if dates else None,
            "coverage": len(names) / len(A_SHARE_INDEXES),
            "indexes": indexes,
            "missing": [name for name in A_SHARE_INDEXES if name not in names],
            "requested": len(A_SHARE_INDEXES),
            "total_batches": 1,
            "reused_batches": 1 if reused else 0,
            "fetched_batches": 0 if reused else 1,
            "refresh_mode": self.refresh_mode,
            "raw": batch,
        }

    def _premarket_industry(self) -> dict[str, Any]:
        current = shanghai_now(self.now)
        mapping = load_mapping(self.root / "config" / "eastmoney_industry_mapping.yaml")
        batches: list[dict[str, Any]] = []
        reused_count = 0
        fetched_count = 0
        for index in range(11):
            batch, reused = self._load_or_fetch_batch("industry", index)
            batches.append(batch)
            if reused:
                reused_count += 1
            else:
                fetched_count += 1
        try:
            self.jobs._aggregate_industry(now=current, refresh_mode=self.refresh_mode)
        except Exception:
            pass
        found = {}
        for batch in batches:
            for observation in parse_industry_tables(batch.get("response") or {}):
                found[observation.source_industry] = observation
        rows, missing = [], []
        for industry, proxy in mapping.items():
            observation = found.get(proxy)
            if observation is None:
                missing.append({"industry": industry, "proxy_industry": proxy})
                continue
            row = score_observation(observation)
            row.update({"industry": industry, "proxy_industry": proxy, "is_proxy": industry != proxy})
            rows.append(row)
        rows.sort(key=lambda item: item["total_score"], reverse=True)
        for rank, row in enumerate(rows, 1):
            row["rank"] = rank
        if not rows:
            free = fetch_free_55_industry_rotation(self.root, now=current)
            if free.get("ranking"):
                return {
                    **free,
                    "reused_batches": 0,
                    "fetched_batches": 11,
                    "refresh_mode": self.refresh_mode,
                }
        return {
            "date": current.date().isoformat(),
            "data_as_of": next((row.get("dates", [None])[0] for row in rows if row.get("dates")), None),
            "coverage": len(rows) / len(mapping) if mapping else 0,
            "ranking": rows,
            "missing": missing,
            "requested": len(mapping),
            "total_batches": 11,
            "reused_batches": reused_count,
            "fetched_batches": fetched_count,
            "refresh_mode": self.refresh_mode,
            "raw_batches": batches,
        }

    def _premarket_overseas(self) -> dict[str, Any]:
        current = shanghai_now(self.now)
        batches: list[dict[str, Any]] = []
        reused_count = 0
        fetched_count = 0
        for index in range(6):
            batch, reused = self._load_or_fetch_batch("overseas", index)
            batches.append(batch)
            if reused:
                reused_count += 1
            else:
                fetched_count += 1
        try:
            self.jobs._aggregate_overseas(now=current, refresh_mode=self.refresh_mode)
        except Exception:
            pass
        items = []
        requested = 0
        for batch in batches:
            requested += len(batch.get("requested") or [])
            for table_item in self._tables(batch.get("response") or {}):
                table = table_item.get("table") or {}
                name_map = {str(value): str(key) for key, value in (table_item.get("nameMap") or {}).items()}
                items.append({
                    "entity": table_item.get("entityName"),
                    "dates": table.get("headName") or [],
                    "changes": table.get(name_map.get("涨跌幅", ""), []),
                    "closes": table.get(name_map.get("收盘价", ""), []),
                })
        if not items:
            free = fetch_free_overseas_mapping(now=current)
            if free.get("items"):
                return {
                    **free,
                    "reused_batches": 0,
                    "fetched_batches": 6,
                    "refresh_mode": self.refresh_mode,
                }
        return {
            "date": current.date().isoformat(),
            "coverage": len(items) / requested if requested else 0,
            "requested": requested,
            "returned": len(items),
            "items": items,
            "total_batches": 6,
            "reused_batches": reused_count,
            "fetched_batches": fetched_count,
            "refresh_mode": self.refresh_mode,
            "raw_batches": batches,
        }

    def _industry_cached_fetch(
        self,
        *,
        chain: str,
        operation: str,
        tier: str,
        query: str,
        use_news_api: bool,
        source: str,
        verified: str = "不适用",
    ) -> dict[str, Any]:
        current = shanghai_now(self.now)
        cache_path = self.root / "data_cache" / "raw" / "industry_research" / _safe_slug(chain) / f"{operation}.json"
        if tier != "tier0" and cache_path.exists() and self.refresh_mode != "force_all":
            cached = _read_json_safe(cache_path)
            cached_resp = cached.get("response")
            if self._is_usable_payload(cached_resp) and cached.get("fetched_at"):
                if tier == "tier1":
                    ok, reason = can_reuse_tier1_a_share(cached["fetched_at"], current, refresh_mode=self.refresh_mode)
                elif tier == "tier3":
                    ok, reason = can_reuse_tier3_overseas(cached["fetched_at"], current, continuous=False, refresh_mode=self.refresh_mode)
                else:
                    inv_ann = False
                    if operation == "industry_constituents":
                        leaders = self._extract_cached_leader_tickers(cached_resp)
                        if leaders:
                            inv_ann = self._has_new_leader_earnings_announcement(leaders, str(cached["fetched_at"]))
                    ok, reason = can_reuse_tier4_low_freq(
                        cached["fetched_at"],
                        current,
                        refresh_mode=self.refresh_mode,
                        max_age_hours=24.0,
                        invalidated_by_announcement=inv_ann,
                    )
                if ok:
                    cached_source = str(cached.get("source") or source)
                    real_as_of = str(cached.get("data_as_of") or self._extract_source_as_of(cached_resp, tier=tier, now=current))
                    res = self._result(
                        {
                            "query": cached.get("query") or query,
                            "response": cached_resp,
                            "cached": True,
                            "cache_reason": reason,
                            "stale": is_stale_reuse_reason(reason),
                            "data_as_of": real_as_of,
                        },
                        source=f"{cached_source}（{reason}）",
                        has_data=True,
                        verified=verified,
                        fetched_at=str(cached["fetched_at"]),
                    )
                    if is_stale_reuse_reason(reason):
                        res["validation_warnings"] = [f"陈旧缓存复用（实际数据日 {real_as_of}）：{reason}"]
                    return res

        now_iso = current.isoformat(timespec="seconds")
        response: Any = None
        fallback_reason = ""
        if self.connector is not None:
            try:
                raw_resp = self.connector.search_news(query) if use_news_api else self.connector.finance_data(query)
                if is_valid_eastmoney_api_response(raw_resp):
                    response = raw_resp
                else:
                    msg = str((raw_resp or {}).get("message") or (raw_resp or {}).get("msg") or "状态异常/数据为空") if isinstance(raw_resp, dict) else "响应无效"
                    fallback_reason = f"妙想接口不可用（{msg}）"
            except Exception as exc:
                fallback_reason = f"妙想接口异常（{exc}）"
        else:
            fallback_reason = "未配置东财妙想 Key"

        final_source = source
        has_data = bool(response)

        # Auto-fallback to zero-quota multi-channel engine whenever Miaoxiang fails or is exhausted.
        # For constituents, also enrich with structured leader valuation/financial snapshots even if Miaoxiang succeeded.
        if not has_data:
            try:
                bundle = self._get_free_chain_bundle(chain)
                free_payload, free_ok, free_label = self._extract_free_chain_section(bundle, operation)
                if free_ok:
                    response = free_payload
                    has_data = True
                    final_source = free_label
            except Exception as exc:
                fallback_reason = f"{fallback_reason}；零积分通道异常（{exc}）"
        elif operation == "industry_constituents":
            try:
                bundle = self._get_free_chain_bundle(chain)
                free_payload, free_ok, _ = self._extract_free_chain_section(bundle, operation)
                if free_ok and isinstance(response, dict):
                    response = {
                        **response,
                        "structured_leaders": free_payload.get("data") or {},
                    }
                    final_source = f"{source} + 东方财富实时市值/财务表（零积分补充）"
            except Exception:
                pass

        real_as_of = self._extract_source_as_of(response, tier=tier, now=current)
        if has_data:
            _write_json_atomic(
                cache_path,
                {
                    "query": query,
                    "source": final_source,
                    "data_as_of": real_as_of,
                    "response": response,
                    "fetched_at": now_iso,
                },
            )
        return self._result(
            {
                "query": query,
                "response": response or {},
                "cached": False,
                "fallback_reason": fallback_reason if not (self.connector and response and response.get("engine") != "free_market_data") else "",
                "data_as_of": real_as_of,
            },
            source=f"{final_source}（实时）" if tier == "tier0" else final_source,
            has_data=has_data,
            verified=verified,
            fetched_at=now_iso,
            error_message=fallback_reason or "多通道接口均未返回有效数据",
        )

    def fetch(self, requirement: DataRequirement, *, subject: dict[str, Any], mode: str, focus: str) -> dict[str, Any]:
        operation = requirement.operation
        chain = str(subject.get("chain_name") or focus or "目标行业")
        if operation == "industry_market":
            return self._industry_cached_fetch(
                chain=chain,
                operation=operation,
                tier="tier1",
                query=f"查询{chain}行业最新涨跌幅、成交额、主力净流入、近20日表现和估值",
                use_news_api=False,
                source="东方财富行业行情",
            )
        if operation == "industry_constituents":
            return self._industry_cached_fetch(
                chain=chain,
                operation=operation,
                tier="tier4",
                query=f"查询{chain}产业链A股核心公司、总市值、营收增速、净利润增速和市盈率",
                use_news_api=False,
                source="东方财富公司与财务数据",
                verified="否",
            )
        if operation == "industry_reports":
            return self._industry_cached_fetch(
                chain=chain,
                operation=operation,
                tier="tier4",
                query=f"检索最近90天{chain}行业研报、公司研报和机构观点",
                use_news_api=True,
                source="东方财富研报与资讯",
                verified="否",
            )
        if operation == "industry_news":
            # Tier 0: always fresh news
            return self._industry_cached_fetch(
                chain=chain,
                operation=operation,
                tier="tier0",
                query=f"检索最近30天{chain}产业政策、订单、价格、技术迭代和供需相关新闻",
                use_news_api=True,
                source="东方财富新闻",
                verified="否",
            )
        if operation == "industry_overseas":
            return self._industry_cached_fetch(
                chain=chain,
                operation=operation,
                tier="tier3",
                query=f"查询与{chain}相关的美股、港股和全球行业指数最新收盘价、涨跌幅及关键经营数据",
                use_news_api=False,
                source="东方财富全球行情",
            )
        if operation == "premarket_indexes":
            payload = self._premarket_indexes()
            src = "东方财富六大A股指数（收盘/时段缓存）" if payload.get("reused_batches") else "东方财富六大A股指数"
            return self._result(payload, source=src, has_data=bool(payload["indexes"]))
        if operation == "premarket_industry":
            payload = self._premarket_industry()
            reused = payload.get("reused_batches", 0)
            fetched = payload.get("fetched_batches", 0)
            src = f"东方财富55行业（复用 {reused} / 新拉 {fetched} 批）"
            return self._result(payload, source=src, has_data=bool(payload["ranking"]))
        if operation == "premarket_overseas":
            payload = self._premarket_overseas()
            reused = payload.get("reused_batches", 0)
            fetched = payload.get("fetched_batches", 0)
            src = f"东方财富全球行情（复用 {reused} / 新拉 {fetched} 批）"
            return self._result(payload, source=src, has_data=bool(payload["items"]))
        if operation == "premarket_geopolitics":
            current = shanghai_now(self.now)
            batch, reused = self._load_or_fetch_batch("geopolitics", 0)
            resp = batch.get("response") or {}
            src = "东方财富国际新闻（实时）" if not reused else "东方财富国际新闻（防抖复用）"
            if not self._is_usable_payload(resp):
                free_geo = fetch_free_geopolitical_news(now=current)
                resp = free_geo
                src = "东方财富免费财经/国际要闻检索（实时零积分）"
                reused = False
            else:
                try:
                    self.jobs._aggregate_geopolitics(now=current, refresh_mode=self.refresh_mode)
                except Exception:
                    pass
            payload = {
                "date": current.date().isoformat(),
                "query": batch.get("query"),
                "response": resp,
                "total_batches": 1,
                "reused_batches": 1 if reused else 0,
                "fetched_batches": 0 if reused else 1,
                "refresh_mode": self.refresh_mode,
            }
            return self._result(
                payload,
                source=src,
                has_data=bool(resp and (resp.get("items") or is_valid_eastmoney_api_response(resp))),
                verified="否",
            )
        raise ValueError(f"不支持的东方财富采集操作：{operation}")


class InformationCollectionService:
    def __init__(
        self,
        db: ResearchDatabase,
        *,
        providers: dict[str, Any],
        recipes: RecipeRegistry | None = None,
    ):
        self.db = db
        self.providers = providers
        self.recipes = recipes or RecipeRegistry()

    def collect(
        self,
        *,
        run_id: str,
        module: str,
        subject: dict[str, Any],
        mode: str,
        focus: str,
        analysis_cutoff: str = "",
        context_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        requirements = self.recipes.build(module, subject, mode)
        cutoff = analysis_cutoff or datetime.now(SHANGHAI).isoformat(timespec="seconds")
        snapshot = self.db.create_data_snapshot(
            run_id=run_id,
            module=module,
            subject=subject,
            analysis_cutoff=cutoff,
        )
        self.db.update_research_run(
            run_id,
            status="running",
            stage="collecting",
            progress_total=len(requirements),
            progress_completed=0,
            snapshot_id=snapshot["id"],
        )
        # Capture local evidence and questions before external providers run.
        for item in context_items or []:
            self.db.save_snapshot_item(snapshot["id"], {
                "entity_type": module, "entity_id": str(subject.get("stock_code") or subject.get("chain_name") or subject.get("target_date") or "market"),
                "provider": "local_research", "original_source": "用户问题与本地材料",
                "status": "loaded", "primary_source_verified": "不适用", "fetched_at": cutoff,
                "data_cutoff": cutoff, **item,
            })
        started: set[int] = set()
        for provider in self.providers.values():
            identity = id(provider)
            if identity in started:
                continue
            started.add(identity)
            hook = getattr(provider, "start_run", None)
            if callable(hook):
                hook(subject=subject, mode=mode, focus=focus)

        completed = 0
        for requirement in requirements:
            provider = self.providers.get(requirement.provider)
            now = datetime.now(SHANGHAI).isoformat(timespec="seconds")
            if provider is None:
                result = {
                    "status": "error",
                    "original_source": requirement.provider,
                    "error_message": f"数据 Provider 未配置：{requirement.provider}",
                    "payload": {},
                }
            else:
                try:
                    result = provider.fetch(requirement, subject=subject, mode=mode, focus=focus)
                except Exception as exc:
                    result = {
                        "status": "error",
                        "original_source": requirement.provider,
                        "error_message": str(exc),
                        "payload": {},
                    }
            payload = result.get("payload")
            status = str(result.get("status") or ("loaded" if payload not in (None, {}, []) else "missing"))
            if status == "loaded" and payload in (None, {}, []):
                status = "missing"
            self.db.save_snapshot_item(snapshot["id"], {
                "requirement_key": requirement.requirement_key,
                "data_type": requirement.data_type,
                "entity_type": requirement.entity_type,
                "entity_id": requirement.parameters["entity_id"],
                "provider": requirement.provider,
                "original_source": str(result.get("original_source") or requirement.provider),
                "request_parameters": requirement.parameters,
                "fetched_at": str(result.get("fetched_at") or now),
                "data_cutoff": str(result.get("data_cutoff") or result.get("fetched_at") or now),
                "status": status,
                "is_secondary_calculation": bool(result.get("is_secondary_calculation")),
                "calculation_method": str(result.get("calculation_method") or ""),
                "primary_source_verified": str(result.get("primary_source_verified") or "否"),
                "validation_warnings": result.get("validation_warnings") or [],
                "error_message": str(result.get("error_message") or result.get("error") or ""),
                "raw_payload_path": str(result.get("raw_payload_path") or ""),
                "raw_hash": str(result.get("raw_hash") or ""),
                "normalized_payload": payload,
            })
            completed += 1
            self.db.update_research_run(run_id, progress_completed=completed)

        self.db.update_research_run(run_id, stage="validating")
        sealed = self.db.seal_data_snapshot(snapshot["id"])
        self.db.update_research_run(run_id, stage="snapshot_ready")
        return sealed
