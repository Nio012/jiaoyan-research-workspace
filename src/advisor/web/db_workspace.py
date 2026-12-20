"""Model profiles, settings, conversations, ideas, trades & attribution persistence."""
from __future__ import annotations

import json
import uuid
from typing import Any

from advisor.web.db_common import json_dumps, json_loads, row_dict, utc_now


class WorkspaceMixin:
    def get_setting(self, key: str, default: str = "") -> str:
        with self.connection() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO app_settings (key,value,updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (key, value, utc_now()),
            )

    def save_trade_record(self, data: dict[str, Any]) -> dict[str, Any]:
        trade_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO trade_records
                   (id,trade_date,trade_time,stock_code,stock_name,action,price,quantity,amount,fee,tax,commission,
                    transfer_fee,industry,strategy_type,trade_reason,thesis,risk_points,confidence_level,is_planned_trade,
                    source_type,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trade_id,
                    str(data["trade_date"]),
                    data.get("trade_time"),
                    str(data["stock_code"]),
                    str(data["stock_name"]),
                    str(data.get("action") or "buy"),
                    float(data.get("price") or 0),
                    float(data.get("quantity") or 0),
                    float(data.get("amount") or (float(data.get("price") or 0) * float(data.get("quantity") or 0))),
                    float(data.get("fee") or 0),
                    float(data.get("tax") or 0),
                    float(data.get("commission") or 0),
                    float(data.get("transfer_fee") or 0),
                    data.get("industry"),
                    data.get("strategy_type"),
                    str(data.get("trade_reason") or ""),
                    str(data.get("thesis") or ""),
                    json_dumps(data.get("risk_points") or []),
                    data.get("confidence_level"),
                    int(bool(data.get("is_planned_trade", True))),
                    str(data.get("source_type") or "manual"),
                    now,
                    now,
                ),
            )
        return self.get_trade_record(trade_id) or {}

    def list_trade_records(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM trade_records ORDER BY trade_date DESC,trade_time DESC,created_at DESC").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["risk_points"] = json_loads(item.get("risk_points"), [])
            result.append(item)
        return result

    def get_trade_record(self, trade_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM trade_records WHERE id=?", (trade_id,)).fetchone()
        result = row_dict(row)
        if result:
            result["risk_points"] = json_loads(result.get("risk_points"), [])
        return result

    def save_trade_attribution(self, data: dict[str, Any]) -> dict[str, Any]:
        attribution_id = str(data.get("id") or uuid.uuid4().hex)
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO trade_attributions
                   (id,trade_record_id,review_date,current_price,realized_pnl,unrealized_pnl,pnl_pct,holding_days,
                    max_favorable_excursion,max_adverse_excursion,benchmark_return,industry_return,
                    excess_return_vs_benchmark,excess_return_vs_industry,attribution_market_beta,
                    attribution_industry_beta,attribution_stock_alpha,attribution_position_sizing,
                    attribution_timing,attribution_luck_or_unclassified,plan_followed,violated_rules,
                    review_conclusion,next_action_suggestion,price_path_analyzed,possible_chasing,
                    possible_early_exit,plan_violation,stop_loss_violation,over_concentration_at_trade,
                    benchmark_comparison_json,industry_comparison_json,chart_snapshot_path,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    attribution_id,
                    str(data["trade_record_id"]),
                    str(data["review_date"]),
                    data.get("current_price"),
                    data.get("realized_pnl"),
                    data.get("unrealized_pnl"),
                    data.get("pnl_pct"),
                    data.get("holding_days"),
                    data.get("max_favorable_excursion"),
                    data.get("max_adverse_excursion"),
                    data.get("benchmark_return"),
                    data.get("industry_return"),
                    data.get("excess_return_vs_benchmark"),
                    data.get("excess_return_vs_industry"),
                    data.get("attribution_market_beta"),
                    data.get("attribution_industry_beta"),
                    data.get("attribution_stock_alpha"),
                    data.get("attribution_position_sizing"),
                    data.get("attribution_timing"),
                    data.get("attribution_luck_or_unclassified"),
                    int(bool(data.get("plan_followed"))) if data.get("plan_followed") is not None else None,
                    json_dumps(data.get("violated_rules") or []),
                    str(data.get("review_conclusion") or ""),
                    data.get("next_action_suggestion"),
                    int(bool(data.get("price_path_analyzed", False))),
                    int(bool(data.get("possible_chasing", False))),
                    int(bool(data.get("possible_early_exit", False))),
                    int(bool(data.get("plan_violation", False))),
                    int(bool(data.get("stop_loss_violation", False))),
                    int(bool(data.get("over_concentration_at_trade", False))),
                    json_dumps(data.get("benchmark_comparison_json") or {}),
                    json_dumps(data.get("industry_comparison_json") or {}),
                    data.get("chart_snapshot_path"),
                    now,
                ),
            )
        return self.get_trade_attribution(attribution_id) or {}

    def list_trade_attributions(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT a.*,t.stock_code,t.stock_name,t.action,t.trade_date
                   FROM trade_attributions a JOIN trade_records t ON t.id=a.trade_record_id
                   ORDER BY a.created_at DESC"""
            ).fetchall()
        return [self._decode_attribution_row(dict(row)) for row in rows]

    def get_trade_attribution(self, attribution_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                """SELECT a.*,t.stock_code,t.stock_name,t.action,t.trade_date
                   FROM trade_attributions a JOIN trade_records t ON t.id=a.trade_record_id WHERE a.id=?""",
                (attribution_id,),
            ).fetchone()
        return self._decode_attribution_row(dict(row)) if row else None

    @staticmethod
    def _decode_attribution_row(row: dict[str, Any]) -> dict[str, Any]:
        row["violated_rules"] = json_loads(row.get("violated_rules"), [])
        row["benchmark_comparison_json"] = json_loads(row.get("benchmark_comparison_json"), {})
        row["industry_comparison_json"] = json_loads(row.get("industry_comparison_json"), {})
        return row

    def list_profiles(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM model_profiles ORDER BY enabled DESC,name").fetchall()]

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            return row_dict(conn.execute("SELECT * FROM model_profiles WHERE id=?", (profile_id,)).fetchone())

    def save_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        profile_id = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO model_profiles (id,name,provider_type,base_url,model,api_style,temperature,context_tokens,output_char_budget,max_tokens,timeout,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name,provider_type=excluded.provider_type,base_url=excluded.base_url,model=excluded.model,
                   api_style=excluded.api_style,temperature=excluded.temperature,context_tokens=excluded.context_tokens,
                   output_char_budget=excluded.output_char_budget,max_tokens=excluded.max_tokens,
                   timeout=excluded.timeout,enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (
                    profile_id,
                    str(data["name"]),
                    str(data.get("provider_type") or "custom"),
                    str(data["base_url"]).rstrip("/"),
                    str(data["model"]),
                    str(data.get("api_style") or "openai_chat"),
                    float(data.get("temperature", 0.3)),
                    int(data.get("context_tokens", 64000)),
                    int(data.get("output_char_budget", 50000)),
                    int(data.get("max_tokens", 6000)),
                    int(data.get("timeout", 120)),
                    int(bool(data.get("enabled", True))),
                    now,
                    now,
                ),
            )
        return self.get_profile(profile_id) or {}

    def list_conversations(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT c.*, COUNT(m.id) AS message_count FROM conversations c
                   LEFT JOIN messages m ON m.conversation_id=c.id GROUP BY c.id ORDER BY c.updated_at DESC"""
            ).fetchall()
        return [dict(row) for row in rows]

    def create_conversation(self, title: str, profile_id: str | None = None, model: str | None = None) -> dict[str, Any]:
        conversation_id, now = uuid.uuid4().hex, utc_now()
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO conversations VALUES (?,?,?,?,?,?)",
                (conversation_id, title[:100] or "新对话", profile_id, model, now, now),
            )
        return self.get_conversation(conversation_id) or {}

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self.connection() as conn:
            return row_dict(conn.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone())

    def list_messages(self, conversation_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT ?", (conversation_id, limit)
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def add_message(self, conversation_id: str, role: str, content: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as conn:
            cursor = conn.execute(
                "INSERT INTO messages (conversation_id,role,content,metadata_json,created_at) VALUES (?,?,?,?,?)",
                (conversation_id, role, content, json.dumps(metadata or {}, ensure_ascii=False), now),
            )
            conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conversation_id))
            row = conn.execute("SELECT * FROM messages WHERE id=?", (cursor.lastrowid,)).fetchone()
        return dict(row)

    def list_ideas(self, status: str = "") -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM ideas", []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY updated_at DESC,id DESC"
        with self.connection() as conn:
            rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        for row in rows:
            row["tags"] = json.loads(row.pop("tags_json") or "[]")
        return rows

    def save_idea(self, data: dict[str, Any], idea_id: int | None = None) -> dict[str, Any]:
        now = utc_now()
        tags = data.get("tags") or []
        if isinstance(tags, str):
            tags = [x.strip() for x in tags.split(",") if x.strip()]
        with self.connection() as conn:
            if idea_id:
                conn.execute(
                    """UPDATE ideas SET title=?,content=?,tags_json=?,status=?,conviction=?,time_horizon=?,updated_at=? WHERE id=?""",
                    (
                        str(data["title"]),
                        str(data["content"]),
                        json.dumps(tags, ensure_ascii=False),
                        str(data.get("status") or "active"),
                        max(1, min(5, int(data.get("conviction", 3)))),
                        str(data.get("time_horizon") or "中期"),
                        now,
                        idea_id,
                    ),
                )
            else:
                cursor = conn.execute(
                    """INSERT INTO ideas (title,content,tags_json,status,conviction,time_horizon,source_conversation_id,source_message_id,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        str(data["title"]),
                        str(data["content"]),
                        json.dumps(tags, ensure_ascii=False),
                        str(data.get("status") or "active"),
                        max(1, min(5, int(data.get("conviction", 3)))),
                        str(data.get("time_horizon") or "中期"),
                        data.get("source_conversation_id"),
                        data.get("source_message_id"),
                        now,
                        now,
                    ),
                )
                idea_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM ideas WHERE id=?", (idea_id,)).fetchone()
        result = dict(row)
        result["tags"] = json.loads(result.pop("tags_json") or "[]")
        return result

    def latest_context(self, report_limit: int = 2, idea_limit: int = 30) -> dict[str, Any]:
        with self.connection() as conn:
            reports = [
                dict(row)
                for row in conn.execute(
                    "SELECT id,report_date,title,markdown_content FROM reports ORDER BY report_date DESC,id DESC LIMIT ?",
                    (report_limit,),
                ).fetchall()
            ]
            ideas = [
                dict(row)
                for row in conn.execute(
                    "SELECT id,title,content,tags_json,conviction,time_horizon FROM ideas WHERE status='active' ORDER BY updated_at DESC LIMIT ?",
                    (idea_limit,),
                ).fetchall()
            ]
        return {"reports": reports, "ideas": ideas}
