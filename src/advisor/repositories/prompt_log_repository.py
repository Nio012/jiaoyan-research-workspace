from __future__ import annotations

import json
import uuid
from typing import Any

from advisor.repositories.base import BaseRepository
from advisor.web.db import utc_now


class PromptLogRepository(BaseRepository):
    @staticmethod
    def _decode(row) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        item["token_usage"] = json.loads(item.get("token_usage") or "{}")
        return item

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        log_id = str(data.get("id") or uuid.uuid4().hex)
        request_id = str(data.get("request_id") or uuid.uuid4().hex)
        created_at = str(data.get("created_at") or utc_now())
        with self.db.connection() as conn:
            conn.execute(
                """INSERT INTO prompt_logs
                   (id,request_id,module_name,prompt_version,provider,model_name,input_hash,input_summary,
                    prompt_text,response_text,token_usage,response_format,status,error_message,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    log_id,
                    request_id,
                    str(data["module_name"]),
                    str(data.get("prompt_version") or "unversioned"),
                    str(data.get("provider") or "unknown"),
                    str(data.get("model_name") or "unknown"),
                    str(data["input_hash"]),
                    str(data.get("input_summary") or ""),
                    str(data.get("prompt_text") or ""),
                    str(data.get("response_text") or ""),
                    json.dumps(data.get("token_usage") or {}, ensure_ascii=False),
                    str(data.get("response_format") or "markdown"),
                    str(data.get("status") or "completed"),
                    str(data.get("error_message") or ""),
                    created_at,
                ),
            )
        return self.get(log_id) or {}

    def get(self, log_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM prompt_logs WHERE id=?", (log_id,)).fetchone()
        return self._decode(row)

    def list_recent(self, limit: int = 100, module_name: str = "") -> list[dict[str, Any]]:
        sql = "SELECT * FROM prompt_logs"
        params: list[Any] = []
        if module_name:
            sql += " WHERE module_name=?"
            params.append(module_name)
        sql += " ORDER BY created_at DESC,rowid DESC LIMIT ?"
        params.append(max(1, min(1000, int(limit))))
        with self.db.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._decode(row) or {} for row in rows]
