"""Daily/weekly reports, industry chain reports, and stock deep-dive report persistence."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.web.db_common import json_dumps, json_loads, row_dict, utc_now


class ReportsMixin:
    def sync_reports(self, project_root: Path) -> dict[str, int]:
        imported = updated = 0
        for frequency in ("daily", "weekly"):
            folder = project_root / "reports" / frequency
            if not folder.exists():
                continue
            for markdown_path in sorted(folder.glob("*.md")):
                markdown = markdown_path.read_text(encoding="utf-8")
                json_path = markdown_path.with_suffix(".json")
                json_text = json_path.read_text(encoding="utf-8") if json_path.exists() else None
                metadata: dict[str, Any] = {}
                if json_text:
                    try:
                        metadata = json.loads(json_text)
                    except json.JSONDecodeError:
                        metadata = {}
                match = re.search(r"(20\d{2}-\d{2}-\d{2})", markdown_path.stem)
                report_date = str(metadata.get("date") or (match.group(1) if match else "unknown"))
                title_line = next(
                    (line.lstrip("# ").strip() for line in markdown.splitlines() if line.startswith("# ")),
                    markdown_path.stem,
                )
                source = str(metadata.get("provider") or ("Eastmoney" if "eastmoney" in markdown_path.stem else "local"))
                now = utc_now()
                generated_at = str(
                    metadata.get("generated_at")
                    or datetime.fromtimestamp(markdown_path.stat().st_mtime, ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
                )
                with self.connection() as conn:
                    existing = conn.execute(
                        "SELECT id FROM reports WHERE markdown_path=?", (str(markdown_path.resolve()),)
                    ).fetchone()
                    conn.execute(
                        """INSERT INTO reports
                           (report_date,frequency,title,markdown_path,json_path,markdown_content,json_content,source,analysis_mode,data_as_of,generated_at,created_at,updated_at,snapshot_id)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(markdown_path) DO UPDATE SET
                           report_date=excluded.report_date,frequency=excluded.frequency,title=excluded.title,
                           json_path=excluded.json_path,markdown_content=excluded.markdown_content,json_content=excluded.json_content,
                           source=excluded.source,analysis_mode=excluded.analysis_mode,data_as_of=excluded.data_as_of,
                           generated_at=excluded.generated_at,updated_at=excluded.updated_at,snapshot_id=excluded.snapshot_id""",
                        (
                            report_date,
                            frequency,
                            title_line,
                            str(markdown_path.resolve()),
                            str(json_path.resolve()) if json_path.exists() else None,
                            markdown,
                            json_text,
                            source,
                            metadata.get("analysis_mode"),
                            metadata.get("data_as_of"),
                            generated_at,
                            now,
                            now,
                            metadata.get("snapshot_id"),
                        ),
                    )
                    if existing:
                        updated += 1
                    else:
                        imported += 1
        return {"imported": imported, "updated": updated}

    def list_reports(self, query: str = "", frequency: str = "") -> list[dict[str, Any]]:
        sql = "SELECT id,report_date,frequency,title,source,analysis_mode,data_as_of,generated_at,updated_at FROM reports WHERE 1=1"
        params: list[Any] = []
        if query:
            sql += " AND (title LIKE ? OR markdown_content LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%"])
        if frequency:
            sql += " AND frequency=?"
            params.append(frequency)
        sql += " ORDER BY generated_at DESC, id DESC"
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def get_report(self, report_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        result = row_dict(row)
        if result and result.get("json_content"):
            try:
                result["structured"] = json.loads(result["json_content"])
            except json.JSONDecodeError:
                result["structured"] = None
        return result

    def get_report_by_path(self, markdown_path: Path) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM reports WHERE markdown_path=?", (str(markdown_path.resolve()),)).fetchone()
        return self.get_report(int(row["id"])) if row else None

    def delete_report_record(self, report_id: int) -> bool:
        with self.connection() as conn:
            cursor = conn.execute("DELETE FROM reports WHERE id=?", (report_id,))
        return cursor.rowcount == 1

    def save_industry_chain_report(self, data: dict[str, Any]) -> dict[str, Any]:
        report_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO industry_chain_reports
                   (id,chain_name,report_date,report_title,report_markdown,report_json,input_data_snapshot,
                    source_list,model_name,prompt_version,created_at,updated_at,snapshot_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    report_id,
                    str(data["chain_name"]),
                    str(data["report_date"]),
                    str(data["report_title"]),
                    str(data["report_markdown"]),
                    json_dumps(data.get("report_json")),
                    json_dumps(data.get("input_data_snapshot")),
                    json_dumps(data.get("source_list") or []),
                    str(data.get("model_name") or ""),
                    str(data.get("prompt_version") or ""),
                    now,
                    now,
                    data.get("snapshot_id"),
                ),
            )
            for node in data.get("nodes") or []:
                conn.execute(
                    """INSERT INTO industry_chain_nodes
                       (id,chain_report_id,chain_name,node_type,node_name,description,related_industries,
                        related_stocks,key_metrics,risk_factors,source_list,confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(node.get("id") or uuid.uuid4().hex),
                        report_id,
                        str(data["chain_name"]),
                        str(node["node_type"]),
                        str(node["node_name"]),
                        str(node.get("description") or ""),
                        json_dumps(node.get("related_industries") or []),
                        json_dumps(node.get("related_stocks") or []),
                        json_dumps(node.get("key_metrics") or {}),
                        json_dumps(node.get("risk_factors") or []),
                        json_dumps(node.get("source_list") or []),
                        str(node.get("confidence") or "low"),
                    ),
                )
        return self.get_industry_chain_report(report_id) or {}

    def list_industry_chain_reports(self, query: str = "") -> list[dict[str, Any]]:
        sql = """SELECT id,chain_name,report_date,report_title,model_name,prompt_version,created_at,updated_at
                 FROM industry_chain_reports WHERE 1=1"""
        params: list[Any] = []
        if query:
            sql += " AND (chain_name LIKE ? OR report_title LIKE ? OR report_markdown LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%", f"%{query}%"])
        sql += " ORDER BY created_at DESC"
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]

    def get_industry_chain_report(self, report_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM industry_chain_reports WHERE id=?", (report_id,)).fetchone()
            nodes = conn.execute(
                "SELECT * FROM industry_chain_nodes WHERE chain_report_id=? ORDER BY node_type,node_name",
                (report_id,),
            ).fetchall()
        result = row_dict(row)
        if not result:
            return None
        for field in ("report_json", "input_data_snapshot", "source_list"):
            result[field] = json_loads(result.get(field), [] if field == "source_list" else {})
        result["nodes"] = []
        for node in nodes:
            item = dict(node)
            for field in ("related_industries", "related_stocks", "risk_factors", "source_list"):
                item[field] = json_loads(item.get(field), [])
            item["key_metrics"] = json_loads(item.get("key_metrics"), {})
            result["nodes"].append(item)
        return result

    def save_stock_deep_dive_report(self, data: dict[str, Any]) -> dict[str, Any]:
        report_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO stock_deep_dive_reports
                   (id,stock_code,stock_name,report_date,report_markdown,report_json,financial_snapshot,
                    business_snapshot,news_snapshot,technical_snapshot,source_list,model_name,prompt_version,created_at,snapshot_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    report_id,
                    str(data["stock_code"]),
                    str(data["stock_name"]),
                    str(data["report_date"]),
                    str(data["report_markdown"]),
                    json_dumps(data.get("report_json")),
                    json_dumps(data.get("financial_snapshot")),
                    json_dumps(data.get("business_snapshot")),
                    json_dumps(data.get("news_snapshot")),
                    json_dumps(data.get("technical_snapshot")),
                    json_dumps(data.get("source_list") or []),
                    str(data.get("model_name") or ""),
                    str(data.get("prompt_version") or ""),
                    now,
                    data.get("snapshot_id"),
                ),
            )
        return self.get_stock_deep_dive_report(report_id) or {}

    def list_stock_deep_dive_reports(self, query: str = "") -> list[dict[str, Any]]:
        sql = """SELECT id,stock_code,stock_name,report_date,model_name,prompt_version,report_json,
                        length(report_markdown) AS report_chars,created_at
                 FROM stock_deep_dive_reports WHERE 1=1"""
        params: list[Any] = []
        if query:
            sql += " AND (stock_code LIKE ? OR stock_name LIKE ? OR report_markdown LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%", f"%{query}%"])
        sql += " ORDER BY created_at DESC"
        with self.connection() as conn:
            rows = []
            for row in conn.execute(sql, params).fetchall():
                item = dict(row)
                report_json = json_loads(item.pop("report_json", None), {})
                item["research_mode"] = report_json.get("research_mode") or ""
                item["quality_warnings"] = report_json.get("quality_warnings") or []
                rows.append(item)
            return rows

    def get_stock_deep_dive_report(self, report_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM stock_deep_dive_reports WHERE id=?", (report_id,)).fetchone()
        result = row_dict(row)
        if not result:
            return None
        for field in ("report_json", "financial_snapshot", "business_snapshot", "news_snapshot", "technical_snapshot", "source_list"):
            try:
                result[field] = json.loads(result.get(field) or "{}")
            except json.JSONDecodeError:
                result[field] = {} if field != "source_list" else []
        return result
