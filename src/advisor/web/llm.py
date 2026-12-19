from __future__ import annotations

from advisor.llm.agy_cli import is_keyless_profile
from advisor.web.long_term_memory import SESSION_LOCKS, update_memory

import json
from pathlib import Path

from advisor.llm import LLMClient, LLMError
from advisor.web.db import ResearchDatabase
from advisor.web.research_sessions import ResearchSessionService, context_prompt
from advisor.web.research_evidence import EVIDENCE_RULES


def build_research_context(db: ResearchDatabase, project_root: Path) -> str:
    fixed_prompt = (project_root / "config" / "research_prompt.md").read_text(encoding="utf-8")
    context = db.latest_context()
    report_parts = []
    for report in context["reports"]:
        report_parts.append(f"### {report['report_date']} {report['title']}\n{report['markdown_content'][:14000]}")
    idea_parts = []
    for idea in context["ideas"]:
        tags = ",".join(json.loads(idea["tags_json"] or "[]"))
        idea_parts.append(f"- [观点#{idea['id']}｜确信度{idea['conviction']}/5｜{idea['time_horizon']}｜{tags}] {idea['title']}: {idea['content']}")
    return (
        f"{fixed_prompt}\n\n"
        "# 对话研究规则\n"
        "用户观点是研究假设，不是事实。回答时要指出它与数据的一致或冲突之处，并给出可证伪条件。"
        "不得泄露 API Key，不得给出无理由强制买卖指令。\n\n"
        f"# 当前有效研究观点\n{chr(10).join(idea_parts) or '暂无'}\n\n"
        f"# 最近研究报告\n{chr(10).join(report_parts) or '暂无'}"
    )


class ChatService:
    def __init__(self, db: ResearchDatabase, secrets, project_root: Path, client: LLMClient | None = None):
        self.db, self.secrets, self.project_root = db, secrets, project_root
        self.client = client or LLMClient()

    def send(self, content: str, profile_id: str, conversation_id: str | None = None) -> dict[str, Any]:
        sessions=ResearchSessionService(self.db)
        session=sessions.for_conversation(conversation_id) if conversation_id else None
        if session: conversation_id=session['conversation_id']
        with SESSION_LOCKS[conversation_id or 'unbound']:
            return self._send(content,profile_id,conversation_id)

    def _send(self, content: str, profile_id: str, conversation_id: str | None = None) -> dict[str, Any]:
        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("模型配置不存在或未启用")
        api_key = None if is_keyless_profile(profile) else self.secrets.get(profile_id)
        if not api_key and not is_keyless_profile(profile) and not getattr(self.client, "supports_mock_fallback", False):
            raise ValueError("该模型尚未保存 API Key")
        if not conversation_id:
            conversation = self.db.create_conversation(content.strip()[:36] or "新对话", profile_id, profile["model"])
            conversation_id = conversation["id"]
        self.db.add_message(conversation_id, "user", content)
        history = self.db.list_messages(conversation_id, limit=20)
        sessions = ResearchSessionService(self.db)
        session = sessions.for_conversation(conversation_id)
        research_context = (
            EVIDENCE_RULES + "\n" + context_prompt(sessions.snapshot(session["id"], session["module"], session["subject"]))
            if session else build_research_context(self.db, self.project_root)
        )
        messages = [{"role": "system", "content": research_context}]
        messages.extend({"role": m["role"], "content": m["content"]} for m in history if m["role"] in {"user", "assistant"})
        answer, usage = self.client.complete(
            profile,
            api_key,
            messages,
            module_name="research_chat",
            prompt_version="inline-1.0.0",
            input_summary=content[:500],
            response_format="markdown",
        )
        assistant = self.db.add_message(conversation_id, "assistant", answer, {"profile_id": profile_id, "model": profile["model"], "usage": usage})
        memory=update_memory(sessions,session,assistant,content,profile,api_key,self.client) if session else None
        return {"conversation_id": conversation_id, "message": assistant, "usage": usage, "memory":memory}
