from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pandas as pd
import yaml
from dotenv import load_dotenv

from advisor.connectors.akshare_connector import AKShareConnector
from advisor.connectors.macro_connector import MacroConnector
from advisor.connectors.mock_connector import INDEXES, OVERSEAS, mock_fundamentals, mock_ohlcv
from advisor.connectors.overseas_connector import OverseasConnector
from advisor.data.cache import FileCache
from advisor.data.schema import DataQuality, ResearchReport
from advisor.features.relative_strength import relative_returns
from advisor.features.technical_rating import technical_rating
from advisor.scoring.industry_rotation_score import industry_total
from advisor.scoring.market_regime_score import market_regime
from advisor.scoring.overseas_mapping_score import map_overseas
from advisor.scoring.risk_score import risk_score
from advisor.scoring.stock_leader_score import leader_scores


class AdvisorEngine:
    def __init__(self, root: Path):
        self.root = root
        load_dotenv(root / ".env")
        self.mode = os.getenv("ADVISOR_DATA_MODE", "mock").lower()
        self.cache = FileCache(root / "data_cache" / "raw")
        self.quality = DataQuality()
        self.weights = self._yaml("scoring_weights.yaml")["industry"]
        self.pool = [x for values in self._yaml("industry_pool.yaml")["groups"].values() for x in values]
        self.watchlist = self._yaml("watchlist.yaml")["stocks"]

    def _yaml(self, name: str) -> dict:
        return yaml.safe_load((self.root / "config" / name).read_text(encoding="utf-8"))

    def _apply_ranking_history(self, ranked: list, day: date) -> None:
        """Compare with the latest earlier snapshot, then persist today's ranking."""
        folder = self.root / "data_cache" / "processed"
        folder.mkdir(parents=True, exist_ok=True)
        previous_files = sorted(path for path in folder.glob("industry_ranking_*.csv") if path.stem.removeprefix("industry_ranking_") < day.isoformat())
        previous = {}
        if previous_files:
            old = pd.read_csv(previous_files[-1])
            previous = dict(zip(old["industry"], old["rank"]))
        for item in ranked:
            old_rank = previous.get(item.industry)
            item.rank_change = int(old_rank - item.rank) if old_rank is not None else 0
        pd.DataFrame([item.model_dump() for item in ranked]).to_csv(folder / f"industry_ranking_{day.isoformat()}.csv", index=False)

    def _frame(self, kind: str, key: str, day: date) -> pd.DataFrame:
        if self.mode == "mock":
            frame = mock_ohlcv(f"{kind}:{key}", day)
            self.cache.put_frame(kind, key, frame)
            return frame
        try:
            connector = AKShareConnector()
            frame = connector.stock_daily(key, day) if kind in {"stocks", "indexes"} else connector.industry_daily(key, day)
            self.cache.put_frame(kind, key, frame)
            return frame
        except Exception as exc:
            cached = self.cache.get_frame(kind, key)
            if cached is not None:
                self.quality.stale_sources.append(f"{kind}:{key}")
                self.quality.warnings.append(f"{key} 实时读取失败，使用缓存: {exc}")
                cached["date"] = pd.to_datetime(cached["date"])
                return cached
            self.quality.missing_sources.append(f"akshare:{kind}:{key}")
            self.quality.warnings.append(f"{key} 实时读取失败且无缓存，使用演示数据: {exc}")
            return mock_ohlcv(f"fallback:{kind}:{key}", day)

    def overseas(self, day: date) -> tuple[list[dict], str]:
        frames: dict[str, pd.DataFrame]
        if self.mode == "mock":
            frames = {t: mock_ohlcv(t, day) for t in OVERSEAS}
        else:
            try:
                frames = OverseasConnector().history(OVERSEAS, day)
                for ticker, frame in frames.items():
                    self.cache.put_frame("overseas", ticker, frame)
            except Exception as exc:
                self.quality.missing_sources.append("yfinance")
                self.quality.warnings.append(f"yfinance 不可用，海外模块使用模拟降级数据: {exc}")
                frames = {t: mock_ohlcv(f"fallback:{t}", day) for t in OVERSEAS}
        returns = {t: float(f["close"].iloc[-1] / f["close"].iloc[-2] - 1) for t, f in frames.items() if len(f) > 1}
        mappings = map_overseas(returns)
        broad = sum(returns.get(t, 0) for t in ("^GSPC", "^IXIC", "^NDX")) / 3
        sentiment = "Risk-on" if broad > 0.005 else "Risk-off" if broad < -0.005 else "Neutral"
        return mappings, sentiment

    def analyze_industry(self, name: str, day: date, benchmark: pd.DataFrame | None = None) -> dict:
        benchmark = benchmark if benchmark is not None else self._frame("indexes", "000300.SH", day)
        frame = self._frame("industries", name, day)
        tech = technical_rating(frame, benchmark=benchmark, industry=frame)
        rs = relative_returns(frame, benchmark)
        trend = max(0, min(100, 50 + tech["score"] * 6))
        rs_score = max(0, min(100, 50 + (rs["rs_20d"] * 120 + rs["rs_60d"] * 80)))
        amount_ratio = float(frame["amount"].iloc[-1] / frame["amount"].tail(20).mean()) if "amount" in frame else 1
        moneyflow = max(0, min(100, 50 + (amount_ratio - 1) * 35 + (10 if frame["close"].iloc[-1] > frame["close"].iloc[-2] else -10)))
        seed = sum(ord(c) for c in name)
        fundamental = 45 + seed % 31
        catalyst = 40 + seed % 36
        risk = risk_score(tech)
        score = industry_total(name, {"trend": trend, "relative_strength": rs_score, "moneyflow": moneyflow, "fundamental": fundamental, "catalyst": catalyst, "risk": risk}, self.weights)
        return {"score": score, "technical": tech, "relative_strength": rs, "amount_ratio": round(amount_ratio, 2)}

    def analyze_stock(self, code: str, day: date, name: str | None = None, industry: str | None = None, benchmark: pd.DataFrame | None = None) -> dict:
        item = next((x for x in self.watchlist if x["code"] == code), {})
        name, industry = name or item.get("name", code), industry or item.get("industry", "未分类")
        benchmark = benchmark if benchmark is not None else self._frame("indexes", "000300.SH", day)
        industry_frame = self._frame("industries", industry, day)
        frame = self._frame("stocks", code, day)
        technical = technical_rating(frame, benchmark, industry_frame)
        fundamentals = mock_fundamentals(code)
        if self.mode != "mock":
            self.quality.warnings.append(f"{code} 财务字段当前采用估算占位；生产使用前请接入 Tushare fina_indicator")
        scores = leader_scores(fundamentals, technical)
        confidence = "中" if self.mode == "mock" else "低"
        action = "等待回调确认" if "过热" in "".join(technical["risk_flags"]) else "继续观察" if technical["score"] >= 1 else "降低关注"
        return {"code": code, "name": name, "industry": industry, "fundamentals": fundamentals, "news": {"events": [], "conclusion": "公开公告/新闻未接入或暂无结果", "risk_note": "需人工核验最近7日公告与减持、质押、解禁"}, "technical": technical, "leader_scores": scores, "conclusion": {"attention_level": "高" if max(scores.values()) >= 75 else "中" if max(scores.values()) >= 55 else "低", "action_meaning": action, "watch_trigger": "放量突破前高且行业相对强弱维持上行", "risk_trigger": "跌破MA60或行业趋势转弱", "confidence": confidence}}

    def build(self, day: date, frequency: str = "daily") -> ResearchReport:
        self.quality = DataQuality()
        if self.mode == "mock":
            self.quality.warnings.append("当前为 mock 情景推演：全部行情为固定种子模拟数据，不代表真实市场价格")
        overseas, sentiment = self.overseas(day)
        benchmark = self._frame("indexes", "000300.SH", day)
        index_results = []
        for name, code in INDEXES.items():
            index_results.append({"name": name, "code": code, "technical": technical_rating(self._frame("indexes", code, day))})
        regime = market_regime(index_results)
        regime.reasoning.append(f"海外风险偏好 {sentiment}（仅作映射）")
        ranked = [self.analyze_industry(name, day, benchmark)["score"] for name in self.pool]
        ranked.sort(key=lambda x: x.total_score, reverse=True)
        for rank, item in enumerate(ranked, 1):
            item.rank = rank
        self._apply_ranking_history(ranked, day)
        focus_names = [x.industry for x in ranked[:6]]
        focus = [{"industry": x.industry, "conclusion": x.conclusion, "confidence": "中", "risk": "排名基于公开/模拟可用数据，需结合最新政策与财报核验"} for x in ranked[:6]]
        stock_results = [self.analyze_stock(x["code"], day, x["name"], x["industry"], benchmark) for x in self.watchlist if x["industry"] in focus_names]
        if not stock_results:
            stock_results = [self.analyze_stock(x["code"], day, x["name"], x["industry"], benchmark) for x in self.watchlist[:3]]
        leaders = []
        for industry in sorted({x["industry"] for x in stock_results}):
            candidates = [x for x in stock_results if x["industry"] == industry]
            leaders.append({"industry": industry, "fundamental_leaders": [max(candidates, key=lambda x: x["leader_scores"]["fundamental"])["code"]], "trend_leaders": [max(candidates, key=lambda x: x["leader_scores"]["trend"])["code"]], "elastic_leaders": [max(candidates, key=lambda x: x["leader_scores"]["elastic"])["code"]], "candidate_reason": "观察池内分项评分领先", "risk_note": "候选不等于交易建议，需核验公告与估值"})
        macro = MacroConnector().snapshot(day)
        self.quality.warnings.append("宏观模块 MVP 使用缓存/人工快照语义，实时官方数据待后续 connector 接入")
        self.quality.warnings.append("国际政治事件源未接入本次基础流水线；真实运行必须通过东方财富资讯或其他可追溯来源补齐")
        action = {"focus": [x["code"] for x in stock_results if x["technical"]["score"] >= 4], "hold": [], "wait_for_pullback": [x["code"] for x in stock_results if x["conclusion"]["action_meaning"] == "等待回调确认"], "reduce_attention": [x["code"] for x in stock_results if x["technical"]["score"] < 1], "remove_from_watchlist": []}
        scenario_note = "盘前情景推演，不是当日收盘复盘；所有模拟值仅用于演示系统流程" if self.mode == "mock" else "基于可获得公开数据生成；缺失或降级情况见 data_quality"
        return ResearchReport(date=day, frequency=frequency, analysis_mode="mock" if self.mode == "mock" else ("mixed" if self.quality.missing_sources or self.quality.stale_sources else "real"), data_as_of=day, scenario_note=scenario_note, market_regime=regime, overseas_mapping=overseas, geopolitical_events=[], macro_analysis=macro, industry_ranking=ranked, focus_industries=focus, industry_leaders=leaders, stock_analysis=stock_results, action_suggestions=action, next_watch_items=["隔夜美股科技与半导体表现", "美伊谈判、中东航运与制裁变化", "国内政策及流动性变化", "重点公司公告与业绩预告", "沪深300与重点行业MA20/MA60"], data_quality=self.quality)
