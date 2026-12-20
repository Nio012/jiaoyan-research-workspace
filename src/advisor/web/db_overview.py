"""Decision overview persistence: catalysts, watchlist, syntheses, macro snapshots & briefings."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from advisor.web.db_common import json_dumps, json_loads, utc_now


class OverviewMixin:
    def list_catalysts(self, include_done: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM catalyst_events"
        if not include_done:
            sql += " WHERE status='pending'"
        sql += " ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, event_date ASC, updated_at DESC"
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(sql).fetchall()]

    def save_catalyst(self, data: dict[str, Any], event_id: str | None = None) -> dict[str, Any]:
        cid = str(event_id or data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        title = str(data.get("title") or "").strip()
        event_date = str(data.get("event_date") or "").strip()
        if not title or not event_date:
            raise ValueError("催化剂日期和标题不能为空")
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO catalyst_events
                   (id,event_date,stock_code,stock_name,category,title,impact,verification_note,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   event_date=excluded.event_date,stock_code=excluded.stock_code,stock_name=excluded.stock_name,
                   category=excluded.category,title=excluded.title,impact=excluded.impact,
                   verification_note=excluded.verification_note,status=excluded.status,updated_at=excluded.updated_at""",
                (
                    cid,
                    event_date,
                    str(data.get("stock_code") or "").strip().upper(),
                    str(data.get("stock_name") or "").strip(),
                    str(data.get("category") or "财报/业绩").strip(),
                    title,
                    str(data.get("impact") or "neutral").strip(),
                    str(data.get("verification_note") or "").strip(),
                    str(data.get("status") or "pending").strip(),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM catalyst_events WHERE id=?", (cid,)).fetchone()
        return dict(row) if row else {}

    def delete_catalyst(self, event_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM catalyst_events WHERE id=?", (event_id,))
        return cur.rowcount == 1

    def list_watchlist(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM watchlist_positions ORDER BY target_weight_pct DESC, updated_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def save_watchlist_item(self, data: dict[str, Any]) -> dict[str, Any]:
        code = str(data.get("stock_code") or "").strip().upper()
        name = str(data.get("stock_name") or code).strip()
        if not code:
            raise ValueError("观察池股票代码不能为空")
        wid = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO watchlist_positions
                   (id,stock_code,stock_name,portfolio_role,target_weight_pct,factor_tag,core_thesis,valuation_zone,invalidation_line,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(stock_code) DO UPDATE SET
                   stock_name=excluded.stock_name,portfolio_role=excluded.portfolio_role,
                   target_weight_pct=excluded.target_weight_pct,factor_tag=excluded.factor_tag,
                   core_thesis=excluded.core_thesis,valuation_zone=excluded.valuation_zone,
                   invalidation_line=excluded.invalidation_line,updated_at=excluded.updated_at""",
                (
                    wid,
                    code,
                    name,
                    str(data.get("portfolio_role") or "观察池").strip(),
                    max(0.0, min(100.0, float(data.get("target_weight_pct") or 0))),
                    str(data.get("factor_tag") or "").strip(),
                    str(data.get("core_thesis") or "").strip(),
                    str(data.get("valuation_zone") or "").strip(),
                    str(data.get("invalidation_line") or "").strip(),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM watchlist_positions WHERE stock_code=?", (code,)).fetchone()
        return dict(row) if row else {}

    def delete_watchlist_item(self, item_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM watchlist_positions WHERE id=? OR stock_code=?", (item_id, item_id))
        return cur.rowcount >= 1

    def save_overview_synthesis(self, data: dict[str, Any]) -> dict[str, Any]:
        sid = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO overview_syntheses
                   (id,generated_at,profile_id,model_name,user_focus,summary_markdown,context_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    sid,
                    str(data.get("generated_at") or now),
                    str(data.get("profile_id") or ""),
                    str(data.get("model_name") or ""),
                    str(data.get("user_focus") or ""),
                    str(data.get("summary_markdown") or ""),
                    json_dumps(data.get("context_json") or {}),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM overview_syntheses WHERE id=?", (sid,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["context_json"] = json_loads(res.get("context_json"), {})
        return res

    def list_overview_syntheses(self, limit: int = 10) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT id,generated_at,profile_id,model_name,user_focus,summary_markdown,created_at FROM overview_syntheses ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_macro_snapshot(self, snapshot_date: str, payload: dict[str, Any]) -> None:
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO macro_sentiment_snapshots (snapshot_date, payload_json, updated_at)
                   VALUES (?,?,?) ON CONFLICT(snapshot_date) DO UPDATE SET
                   payload_json=excluded.payload_json, updated_at=excluded.updated_at""",
                (snapshot_date, json_dumps(payload), now),
            )

    def list_macro_snapshots(self, limit: int = 260) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT snapshot_date, payload_json, updated_at FROM macro_sentiment_snapshots ORDER BY snapshot_date DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = json_loads(item.pop("payload_json"), {})
            out.append(item)
        return out

    def list_briefings(self, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM research_briefings"
        if only_enabled:
            sql += " WHERE enabled=1"
        sql += " ORDER BY enabled DESC, updated_at DESC"
        with self.connection() as conn:
            rows = [dict(row) for row in conn.execute(sql).fetchall()]
        for r in rows:
            r["enabled"] = bool(r.get("enabled"))
            r["char_count"] = len(str(r.get("content_text") or ""))
        return rows

    def save_briefing(self, data: dict[str, Any], briefing_id: str | None = None) -> dict[str, Any]:
        bid = str(briefing_id or data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        title = str(data.get("title") or "").strip()
        content = str(data.get("content_text") or "").strip()
        if not title or not content:
            raise ValueError("资料标题和正文内容不能为空")
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO research_briefings
                   (id,title,category,source,source_date,content_text,original_filename,enabled,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   title=excluded.title,category=excluded.category,source=excluded.source,
                   source_date=excluded.source_date,content_text=excluded.content_text,
                   original_filename=excluded.original_filename,enabled=excluded.enabled,updated_at=excluded.updated_at""",
                (
                    bid,
                    title[:140],
                    str(data.get("category") or "宏观政策").strip(),
                    str(data.get("source") or "手动投喂").strip(),
                    str(data.get("source_date") or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()).strip(),
                    content,
                    str(data.get("original_filename") or "").strip(),
                    int(bool(data.get("enabled", True))),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM research_briefings WHERE id=?", (bid,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["enabled"] = bool(res.get("enabled"))
            res["char_count"] = len(str(res.get("content_text") or ""))
        return res

    def toggle_briefing(self, briefing_id: str, enabled: bool) -> dict[str, Any]:
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                "UPDATE research_briefings SET enabled=?, updated_at=? WHERE id=?",
                (int(bool(enabled)), now, briefing_id),
            )
            row = conn.execute("SELECT * FROM research_briefings WHERE id=?", (briefing_id,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["enabled"] = bool(res.get("enabled"))
            res["char_count"] = len(str(res.get("content_text") or ""))
        return res

    def delete_briefing(self, briefing_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM research_briefings WHERE id=?", (briefing_id,))
        return cur.rowcount == 1

    def upsert_industry_flow_daily(
        self,
        board_code: str,
        board_name: str,
        rows: list[dict[str, Any]],
    ) -> int:
        if not board_code or not rows:
            return 0
        now = utc_now()
        payload = [
            (
                str(board_code).strip(),
                str(board_name or "").strip(),
                str(r.get("trade_date") or "")[:10],
                r.get("close"),
                r.get("pct_chg"),
                r.get("main_net_yi"),
                r.get("super_large_net_yi"),
                r.get("large_net_yi"),
                r.get("main_net_pct"),
                r.get("est_amount_yi"),
                now,
            )
            for r in rows
            if r.get("trade_date")
        ]
        if not payload:
            return 0
        with self.connection() as conn:
            conn.executemany(
                """INSERT INTO industry_flow_daily
                   (board_code, board_name, trade_date, close, pct_chg, main_net_yi,
                    super_large_net_yi, large_net_yi, main_net_pct, est_amount_yi, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(board_code, trade_date) DO UPDATE SET
                   board_name=excluded.board_name, close=excluded.close, pct_chg=excluded.pct_chg,
                   main_net_yi=excluded.main_net_yi, super_large_net_yi=excluded.super_large_net_yi,
                   large_net_yi=excluded.large_net_yi, main_net_pct=excluded.main_net_pct,
                   est_amount_yi=excluded.est_amount_yi, updated_at=excluded.updated_at""",
                payload,
            )
        return len(payload)

    def industry_flow_coverage(self) -> dict[str, tuple[str, int]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT board_code, MAX(trade_date) AS latest_date, COUNT(*) AS cnt FROM industry_flow_daily GROUP BY board_code"
            ).fetchall()
        return {str(r["board_code"]): (str(r["latest_date"] or ""), int(r["cnt"] or 0)) for r in rows}

    def get_industry_flow_history(self, board_code: str, *, limit: int = 130) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT trade_date, close, pct_chg, main_net_yi, super_large_net_yi,
                          large_net_yi, main_net_pct, est_amount_yi
                   FROM industry_flow_daily
                   WHERE board_code=?
                   ORDER BY trade_date DESC LIMIT ?""",
                (str(board_code).strip(), int(limit)),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def upsert_report_tracking(self, data: dict[str, Any]) -> dict[str, Any]:
        tid = str(data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO report_tracking_outcomes
                   (id, report_type, report_id, subject_code, subject_name, baseline_date,
                    baseline_price, benchmark_baseline, ret_20d, ret_60d, ret_120d,
                    excess_60d, excess_120d, max_drawdown_120d, latest_price, latest_date,
                    status, invalidation_note, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(report_type, report_id) DO UPDATE SET
                   subject_code=excluded.subject_code, subject_name=excluded.subject_name,
                   baseline_date=excluded.baseline_date, baseline_price=excluded.baseline_price,
                   benchmark_baseline=excluded.benchmark_baseline, ret_20d=excluded.ret_20d,
                   ret_60d=excluded.ret_60d, ret_120d=excluded.ret_120d,
                   excess_60d=excluded.excess_60d, excess_120d=excluded.excess_120d,
                   max_drawdown_120d=excluded.max_drawdown_120d, latest_price=excluded.latest_price,
                   latest_date=excluded.latest_date, status=excluded.status,
                   invalidation_note=excluded.invalidation_note, updated_at=excluded.updated_at""",
                (
                    tid,
                    str(data.get("report_type") or "stock"),
                    str(data.get("report_id") or ""),
                    str(data.get("subject_code") or ""),
                    str(data.get("subject_name") or ""),
                    str(data.get("baseline_date") or "")[:10],
                    data.get("baseline_price"),
                    data.get("benchmark_baseline"),
                    data.get("ret_20d"),
                    data.get("ret_60d"),
                    data.get("ret_120d"),
                    data.get("excess_60d"),
                    data.get("excess_120d"),
                    data.get("max_drawdown_120d"),
                    data.get("latest_price"),
                    str(data.get("latest_date") or "")[:10],
                    str(data.get("status") or "tracking"),
                    str(data.get("invalidation_note") or ""),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM report_tracking_outcomes WHERE report_type=? AND report_id=?",
                (str(data.get("report_type") or "stock"), str(data.get("report_id") or "")),
            ).fetchone()
        return dict(row) if row else {}

    def list_report_tracking(self, *, report_type: str = "", limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM report_tracking_outcomes"
        params: list[Any] = []
        if report_type:
            sql += " WHERE report_type=?"
            params.append(report_type)
        sql += " ORDER BY baseline_date DESC, updated_at DESC LIMIT ?"
        params.append(int(limit))
        with self.connection() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_backtest_strategies(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT id, name, description, spec_json, created_at, updated_at FROM backtest_strategies ORDER BY updated_at DESC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["spec"] = json_loads(item.pop("spec_json", "{}"), {})
            out.append(item)
        return out

    def save_backtest_strategy(self, data: dict[str, Any], strategy_id: str | None = None) -> dict[str, Any]:
        sid = str(strategy_id or data.get("id") or uuid.uuid4().hex[:12])
        now = utc_now()
        spec = data.get("spec") if isinstance(data.get("spec"), dict) else dict(data)
        name = str(data.get("name") or spec.get("name") or "").strip()
        if not name:
            raise ValueError("策略名称不能为空")
        spec["name"] = name
        desc = str(data.get("description") or spec.get("description") or "").strip()
        with self.connection() as conn:
            conn.execute(
                """INSERT INTO backtest_strategies (id, name, description, spec_json, created_at, updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                   name=excluded.name, description=excluded.description,
                   spec_json=excluded.spec_json, updated_at=excluded.updated_at""",
                (sid, name[:120], desc[:500], json_dumps(spec), now, now),
            )
            row = conn.execute("SELECT * FROM backtest_strategies WHERE id=?", (sid,)).fetchone()
        res = dict(row) if row else {}
        if res:
            res["spec"] = json_loads(res.pop("spec_json", "{}"), {})
        return res

    def delete_backtest_strategy(self, strategy_id: str) -> bool:
        with self.connection() as conn:
            cur = conn.execute("DELETE FROM backtest_strategies WHERE id=?", (strategy_id,))
        return cur.rowcount == 1
