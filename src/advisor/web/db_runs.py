"""Data jobs, research runs, sealed snapshots, full pipeline runs & prompt-log maintenance."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from advisor.web.data_freshness import batch_status, latest_current_processed
from advisor.web.db_common import json_dumps, json_loads, row_dict, utc_now


class RunsAndJobsMixin:
    def pipeline_status(self, project_root: Path, now: datetime | None = None) -> dict[str, Any]:
        processed = project_root / "data_cache" / "processed"
        indexes_status = batch_status(project_root, "indexes", 1, now)
        industry_status = batch_status(project_root, "industry", 11, now)
        overseas_status = batch_status(project_root, "overseas", 6, now)
        geopolitics_status = batch_status(project_root, "geopolitics", 1, now)
        indexes, _ = latest_current_processed(processed, "eastmoney_indexes_*.json", "indexes", now)
        industry, _ = latest_current_processed(processed, "eastmoney_industry_rotation_*.json", "industry", now)
        overseas, _ = latest_current_processed(processed, "eastmoney_overseas_*.json", "overseas", now)
        indexes_status["coverage"] = indexes.get("coverage", 0)
        if float(indexes_status["coverage"] or 0) >= 1:
            indexes_status["completed"] = 1
            indexes_status["stale"] = 0
        industry_status["coverage"] = industry.get("coverage", 0)
        overseas_status["coverage"] = overseas.get("coverage", 0)
        return {
            "indexes_batches": indexes_status,
            "industry_batches": industry_status,
            "overseas_batches": overseas_status,
            "geopolitics_batches": geopolitics_status,
            "external_resume_required": True,
            "jobs": self.list_jobs(limit=5),
        }

    def create_job(self, job_type: str, total_batches: int) -> dict[str, Any]:
        job_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO data_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, job_type, "queued", 0, total_batches, 0, "等待启动", "[]", now, now, None),
            )
        return self.get_job(job_id) or {}

    def update_job(self, job_id: str, **values: Any) -> dict[str, Any]:
        allowed = {"status", "current_batch", "completed_batches", "message", "errors_json", "finished_at"}
        clean = {k: v for k, v in values.items() if k in allowed}
        clean["updated_at"] = utc_now()
        if not clean:
            return self.get_job(job_id) or {}
        sql = "UPDATE data_jobs SET " + ",".join(f"{key}=?" for key in clean) + " WHERE id=?"
        with self.connection() as conn:
            conn.execute(sql, [*clean.values(), job_id])
        return self.get_job(job_id) or {}

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM data_jobs WHERE id=?", (job_id,)).fetchone()
        result = row_dict(row)
        if result:
            result["errors"] = json.loads(result.pop("errors_json") or "[]")
        return result

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM data_jobs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["errors"] = json.loads(item.pop("errors_json") or "[]")
            result.append(item)
        return result

    def create_research_run(
        self,
        *,
        module: str,
        subject: dict[str, Any],
        request_payload: dict[str, Any],
        profile_id: str = "",
        model_name: str = "",
    ) -> dict[str, Any]:
        run_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO research_runs
                   (id,module,subject_json,request_json,profile_id,model_name,status,stage,
                    progress_total,progress_completed,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,'queued','queued',0,0,?,?)""",
                (run_id, module, json_dumps(subject), json_dumps(request_payload), profile_id, model_name, now, now),
            )
        return self.get_research_run(run_id) or {}

    def get_research_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM research_runs WHERE id=?", (run_id,)).fetchone()
        result = row_dict(row)
        if result:
            result["subject"] = json_loads(result.pop("subject_json", None), {})
            result["request"] = json_loads(result.pop("request_json", None), {})
            result["errors"] = json_loads(result.pop("errors_json", None), [])
        return result

    def update_research_run(self, run_id: str, **values: Any) -> dict[str, Any]:
        allowed = {
            "status", "stage", "progress_total", "progress_completed", "snapshot_id",
            "report_id", "error_message", "errors_json", "finished_at",
        }
        clean = {key: value for key, value in values.items() if key in allowed}
        clean["updated_at"] = utc_now()
        sql = "UPDATE research_runs SET " + ",".join(f"{key}=?" for key in clean) + " WHERE id=?"
        with self.connection() as conn:
            conn.execute(sql, [*clean.values(), run_id])
        return self.get_research_run(run_id) or {}

    def list_research_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT id FROM research_runs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [run for row in rows if (run := self.get_research_run(str(row["id"]))) is not None]

    def create_data_snapshot(
        self,
        *,
        run_id: str,
        module: str,
        subject: dict[str, Any],
        analysis_cutoff: str,
    ) -> dict[str, Any]:
        snapshot_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO data_snapshots
                   (id,run_id,module,subject_json,analysis_cutoff,status,created_at)
                   VALUES (?,?,?,?,?,'collecting',?)""",
                (snapshot_id, run_id, module, json_dumps(subject), analysis_cutoff, now),
            )
            conn.execute(
                "UPDATE research_runs SET snapshot_id=?,updated_at=? WHERE id=?",
                (snapshot_id, now, run_id),
            )
        return self.get_data_snapshot(snapshot_id) or {}

    def save_snapshot_item(self, snapshot_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self.connection() as conn:
            snapshot = conn.execute("SELECT status FROM data_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            if not snapshot:
                raise ValueError("数据快照不存在")
            if snapshot["status"] == "sealed":
                raise ValueError("数据快照已封存，不能修改")
            item_id, now = uuid.uuid4().hex, utc_now()
            conn.execute(
                """INSERT INTO data_snapshot_items
                   (id,snapshot_id,requirement_key,data_type,entity_type,entity_id,provider,original_source,
                    request_parameters,fetched_at,data_cutoff,status,is_secondary_calculation,calculation_method,
                    primary_source_verified,validation_warnings,error_message,raw_payload_path,raw_hash,
                    normalized_payload,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    item_id, snapshot_id, str(data["requirement_key"]), str(data["data_type"]),
                    str(data["entity_type"]), str(data["entity_id"]), str(data["provider"]),
                    str(data["original_source"]), json_dumps(data.get("request_parameters")),
                    str(data.get("fetched_at") or ""), str(data.get("data_cutoff") or ""),
                    str(data.get("status") or "missing"), int(bool(data.get("is_secondary_calculation"))),
                    str(data.get("calculation_method") or ""), str(data.get("primary_source_verified") or "否"),
                    json_dumps(data.get("validation_warnings") or []), str(data.get("error_message") or ""),
                    str(data.get("raw_payload_path") or ""), str(data.get("raw_hash") or ""),
                    json_dumps(data.get("normalized_payload")), now,
                ),
            )
            row = conn.execute("SELECT * FROM data_snapshot_items WHERE id=?", (item_id,)).fetchone()
        return self._decode_snapshot_item(dict(row))

    @staticmethod
    def _decode_snapshot_item(item: dict[str, Any]) -> dict[str, Any]:
        item["request_parameters"] = json_loads(item.get("request_parameters"), {})
        item["validation_warnings"] = json_loads(item.get("validation_warnings"), [])
        item["normalized_payload"] = json_loads(item.get("normalized_payload"), {})
        item["is_secondary_calculation"] = bool(item.get("is_secondary_calculation"))
        return item

    def get_data_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM data_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            items = conn.execute(
                "SELECT * FROM data_snapshot_items WHERE snapshot_id=? ORDER BY created_at,id",
                (snapshot_id,),
            ).fetchall()
        result = row_dict(row)
        if not result:
            return None
        result["subject"] = json_loads(result.pop("subject_json", None), {})
        result["data_gaps"] = json_loads(result.pop("data_gaps_json", None), [])
        result["items"] = [self._decode_snapshot_item(dict(item)) for item in items]
        return result

    def seal_data_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        snapshot = self.get_data_snapshot(snapshot_id)
        if not snapshot:
            raise ValueError("数据快照不存在")
        if snapshot["status"] == "sealed":
            return snapshot
        items = snapshot["items"]
        research_data = [item for item in items if not item["requirement_key"].startswith("research.")]
        fully_loaded = [
            item for item in research_data
            if item["status"] == "loaded" and not item.get("validation_warnings")
        ]
        loaded = len(fully_loaded)
        gaps = []
        for item in items:
            warnings = item.get("validation_warnings") or []
            if item["status"] == "loaded" and not warnings:
                continue
            gaps.append({
                "requirement_key": item["requirement_key"],
                "data_type": item["data_type"],
                "status": "partial" if item["status"] == "loaded" else item["status"],
                "error": "；".join(str(value) for value in warnings) if warnings else item["error_message"],
            })
        now = utc_now()
        completeness = loaded / len(research_data) if research_data else 0.0
        with self.connection() as conn:
            conn.execute(
                """UPDATE data_snapshots SET status='sealed',completeness=?,item_count=?,loaded_count=?,
                   data_gaps_json=?,sealed_at=? WHERE id=?""",
                (completeness, len(items), loaded, json_dumps(gaps), now, snapshot_id),
            )
        return self.get_data_snapshot(snapshot_id) or {}

    def create_full_pipeline_run(
        self,
        *,
        profile_id: str,
        include_premarket: bool = False,
        step_total: int = 3,
    ) -> dict[str, Any]:
        rid = uuid.uuid4().hex[:12]
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO full_pipeline_runs
                   (id,status,step_index,step_total,stage_label,profile_id,include_premarket,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (rid, "running", 0, int(step_total), "准备启动全量推演…", profile_id, int(bool(include_premarket)), now, now),
            )
        return self.get_full_pipeline_run(rid) or {}

    def list_full_pipeline_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM full_pipeline_runs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for row in rows:
            res = dict(row)
            res["include_premarket"] = bool(res.get("include_premarket"))
            res["warnings"] = json_loads(res.pop("warnings_json", "[]"), [])
            out.append(res)
        return out

    def recover_stale_full_pipeline_runs(self) -> int:
        now = utc_now()
        with self.connection() as conn:
            cur = conn.execute(
                """UPDATE full_pipeline_runs
                   SET status='failed', stage_label='服务重启前推演被中断，请重新发起',
                       error_message='服务重启前任务未完成，已自动清理恢复',
                       finished_at=?, updated_at=?
                   WHERE status IN ('queued','running')""",
                (now, now),
            )
        return int(cur.rowcount or 0)

    def prune_prompt_logs(self, retention_days: int = 30) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days)))).isoformat(timespec="seconds")
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM prompt_logs WHERE created_at < ?", (cutoff,))
        return int(cur.rowcount or 0)

    def update_full_pipeline_run(self, run_id: str, **values: Any) -> dict[str, Any]:
        allowed = {
            "status", "step_index", "step_total", "stage_label", "premarket_report_id",
            "synthesis_id", "warnings_json", "error_message", "finished_at",
        }
        clean = {k: v for k, v in values.items() if k in allowed}
        clean["updated_at"] = utc_now()
        sql = "UPDATE full_pipeline_runs SET " + ",".join(f"{k}=?" for k in clean) + " WHERE id=?"
        with self.connection() as conn:
            conn.execute(sql, [*clean.values(), run_id])
        return self.get_full_pipeline_run(run_id) or {}

    def get_full_pipeline_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM full_pipeline_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            return None
        res = dict(row)
        res["include_premarket"] = bool(res.get("include_premarket"))
        res["warnings"] = json_loads(res.pop("warnings_json", "[]"), [])
        return res
