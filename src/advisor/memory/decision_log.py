import csv
from pathlib import Path

from advisor.data.schema import ResearchReport


def append_decision_log(report: ResearchReport, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists()
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["date", "frequency", "market_regime", "exposure", "top_industries", "risks"])
        if not exists:
            writer.writeheader()
        writer.writerow({"date": report.date.isoformat(), "frequency": report.frequency, "market_regime": report.market_regime.status, "exposure": report.market_regime.suggested_equity_exposure, "top_industries": "|".join(x.industry for x in report.industry_ranking[:5]), "risks": "|".join(report.market_regime.risk_points + report.data_quality.warnings)})
    return path

