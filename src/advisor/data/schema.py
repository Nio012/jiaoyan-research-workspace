from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field


class DataQuality(BaseModel):
    missing_sources: list[str] = Field(default_factory=list)
    stale_sources: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class MarketRegime(BaseModel):
    status: Literal["Risk-on", "Neutral", "Risk-off", "High-risk"]
    suggested_equity_exposure: str
    reasoning: list[str]
    risk_points: list[str] = Field(default_factory=list)


class IndustryScore(BaseModel):
    industry: str
    total_score: float
    trend_score: float
    relative_strength_score: float
    moneyflow_score: float
    fundamental_score: float
    catalyst_score: float
    risk_score: float
    rank: int = 0
    rank_change: int = 0
    conclusion: str = "观察"


class ResearchReport(BaseModel):
    date: date
    frequency: Literal["daily", "weekly"] = "daily"
    analysis_mode: Literal["mock", "real", "mixed"] = "mock"
    data_as_of: date
    scenario_note: str = ""
    market_regime: MarketRegime
    overseas_mapping: list[dict[str, Any]] = Field(default_factory=list)
    geopolitical_events: list[dict[str, Any]] = Field(default_factory=list)
    macro_analysis: dict[str, Any] = Field(default_factory=dict)
    industry_ranking: list[IndustryScore] = Field(default_factory=list)
    focus_industries: list[dict[str, Any]] = Field(default_factory=list)
    industry_leaders: list[dict[str, Any]] = Field(default_factory=list)
    stock_analysis: list[dict[str, Any]] = Field(default_factory=list)
    action_suggestions: dict[str, list[Any]] = Field(default_factory=dict)
    next_watch_items: list[str] = Field(default_factory=list)
    data_quality: DataQuality = Field(default_factory=DataQuality)
