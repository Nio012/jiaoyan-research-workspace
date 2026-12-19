from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from advisor.web.db import ResearchDatabase, utc_now
from advisor.web.information_collection import InformationCollectionService


class ResearchRunOrchestrator:
    def __init__(self, db: ResearchDatabase, collector: InformationCollectionService):
        self.db = db
        self.collector = collector

    def execute(
        self,
        *,
        run_id: str = "",
        module: str,
        subject: dict[str, Any],
        request_payload: dict[str, Any],
        analysis_callback: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
        profile_id: str = "",
        model_name: str = "",
        analysis_cutoff: str = "",
    ) -> dict[str, Any]:
        if run_id:
            run = self.db.get_research_run(run_id)
            if not run:
                raise ValueError("研究运行不存在")
            if run.get("status") != "queued":
                raise ValueError("研究运行已开始或已结束")
        else:
            run = self.db.create_research_run(
                module=module,
                subject=subject,
                request_payload=request_payload,
                profile_id=profile_id,
                model_name=model_name,
            )
        try:
            snapshot = self.collector.collect(
                run_id=run["id"],
                module=module,
                subject=subject,
                mode=str(request_payload.get("research_mode") or request_payload.get("depth") or "standard"),
                focus=str(request_payload.get("focus") or ""),
                analysis_cutoff=analysis_cutoff,
                **({"context_items": request_payload["_context_items"]} if request_payload.get("_context_items") else {}),
            )
        except Exception as exc:
            return self.db.update_research_run(
                run["id"],
                status="failed",
                stage="collection_failed",
                error_message=str(exc),
                errors_json=json.dumps([{"stage": "collection", "error": str(exc)}], ensure_ascii=False),
                finished_at=utc_now(),
            )

        self.db.update_research_run(run["id"], status="running", stage="analyzing")
        callback_request = {
            **request_payload,
            "subject": subject,
            "profile_id": profile_id or request_payload.get("profile_id", ""),
            "snapshot_id": snapshot["id"],
            "_run_id": run["id"],
        }
        try:
            report = analysis_callback(callback_request, snapshot)
        except Exception as exc:
            current_run = self.db.get_research_run(run["id"]) or {}
            current_stage = str(current_run.get("stage") or "")
            failed_stage = current_stage if current_stage in {"analyzing_rough", "analyzing_final"} else "analysis_failed"
            return self.db.update_research_run(
                run["id"],
                status="failed",
                stage=failed_stage,
                snapshot_id=snapshot["id"],
                error_message=str(exc),
                errors_json=json.dumps([{"stage": "analysis", "error": str(exc)}], ensure_ascii=False),
                finished_at=utc_now(),
            )

        status = "completed_with_gaps" if snapshot.get("data_gaps") or report.get("_question_gaps") else "completed"
        return self.db.update_research_run(
            run["id"],
            status=status,
            stage="completed",
            snapshot_id=snapshot["id"],
            report_id=str(report.get("id") or ""),
            finished_at=utc_now(),
        )
