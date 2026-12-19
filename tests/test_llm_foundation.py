from __future__ import annotations

from pathlib import Path
import json
import urllib.request

import pytest

from advisor.llm.prompt_renderer import PromptRenderer
from advisor.llm.llm_client import LLMClient, LLMError
from advisor.llm.prompt_logger import PromptLogger
from advisor.llm.schemas import LLMRequest, LLMResponse
from advisor.repositories.prompt_log_repository import PromptLogRepository
from advisor.web.db import ResearchDatabase


def test_prompt_renderer_returns_version_and_replaces_variables(tmp_path):
    (tmp_path / "sample.md").write_text("<!-- prompt-version: 1.2.0 -->\n研究 {{name}}", encoding="utf-8")

    rendered = PromptRenderer(tmp_path).render("sample", {"name": "机器人"})

    assert rendered.version == "1.2.0"
    assert rendered.text.endswith("研究 机器人")


def test_prompt_renderer_rejects_missing_variables(tmp_path):
    (tmp_path / "sample.md").write_text("<!-- prompt-version: 1.0.0 -->\n{{name}} {{date}}", encoding="utf-8")

    with pytest.raises(ValueError, match="缺少 Prompt 变量: date"):
        PromptRenderer(tmp_path).render("sample", {"name": "机器人"})


def test_llm_request_and_response_do_not_contain_api_key_fields():
    request = LLMRequest(provider="mock", model="mock-research", messages=[{"role": "user", "content": "研究"}])
    response = LLMResponse(text="结果", provider="mock", model="mock-research", mode="mock")

    assert "api_key" not in request.__dataclass_fields__
    assert "api_key" not in response.__dataclass_fields__


def test_all_required_prompt_templates_are_versioned():
    root = Path(__file__).resolve().parents[1]
    renderer = PromptRenderer(root / "prompts")
    names = {
        "industry_chain_report",
        "industry_chain_chat",
        "stock_deep_dive_report",
        "stock_deep_dive_chat",
        "trade_pre_action_check",
        "trade_attribution_review",
    }

    for name in names:
        template = renderer.load(name)
        assert template.version == "1.0.0"
        assert "不确定" in template.text


PROFILE = {
    "id": "test-profile",
    "name": "测试模型",
    "provider_type": "openai",
    "base_url": "https://example.com/v1",
    "model": "test-model",
    "api_style": "openai_chat",
    "temperature": 0.3,
    "max_tokens": 2000,
}


def test_llm_client_mock_logs_every_call_without_secret(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    repo = PromptLogRepository(db)
    client = LLMClient(logger=PromptLogger(repo))
    secret = "sk-secret-value-for-redaction"

    text, usage = client.complete(
        PROFILE,
        secret,
        [{"role": "user", "content": f"分析机器人；Authorization: Bearer {secret}"}],
        module_name="industry_chain",
        prompt_version="1.0.0",
        input_summary="机器人产业链",
        force_mock=True,
    )

    log = repo.list_recent(1)[0]
    assert usage["mode"] == "mock"
    assert usage["audit_log_id"] == log["id"]
    assert "MOCK" in text
    assert secret not in json.dumps(log, ensure_ascii=False)
    assert "[REDACTED]" in log["prompt_text"]
    assert log["status"] == "mock_completed"


def test_prompt_hash_is_deterministic(tmp_path):
    logger = PromptLogger(PromptLogRepository(ResearchDatabase(tmp_path / "advisor.sqlite3")))

    assert logger.input_hash("同一输入") == logger.input_hash("同一输入")
    assert logger.input_hash("同一输入") != logger.input_hash("不同输入")


def test_llm_client_logs_transport_failure(tmp_path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    repo = PromptLogRepository(db)

    def broken_transport(*args, **kwargs):
        raise RuntimeError("temporary failure")

    client = LLMClient(logger=PromptLogger(repo), transport=broken_transport, retries=0)

    with pytest.raises(LLMError, match="模型调用失败"):
        client.complete(PROFILE, "test-secret", [{"role": "user", "content": "分析"}], module_name="stock_deep_dive")

    log = repo.list_recent(1)[0]
    assert log["status"] == "failed"
    assert "temporary failure" in log["error_message"]


def test_llm_client_does_not_retry_non_retriable_errors(tmp_path):
    attempts = 0

    def rejected_transport(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise LLMError("HTTP 400: invalid request")

    client = LLMClient(
        logger=PromptLogger(PromptLogRepository(ResearchDatabase(tmp_path / "advisor.sqlite3"))),
        transport=rejected_transport,
        retries=2,
    )

    with pytest.raises(LLMError, match="HTTP 400"):
        client.complete(PROFILE, "test-secret", [{"role": "user", "content": "分析"}])

    assert attempts == 1


def test_openai_chat_adds_user_turn_for_system_only_prompts(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @staticmethod
        def read():
            return json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": {}}).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    client = LLMClient(retries=0)
    client._http_complete(PROFILE, "secret", [{"role": "system", "content": "完整研究指令"}], "markdown", 10)

    body = captured["body"]
    messages = body["messages"]
    assert messages[0] == {"role": "system", "content": "完整研究指令"}
    assert messages[-1]["role"] == "user"
    assert "完成任务" in messages[-1]["content"]


def test_openai_chat_omits_max_tokens_when_configured_as_unlimited(monkeypatch):
    captured: dict[str, object] = {}

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        @staticmethod
        def read():
            return json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": {}}).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    profile = {**PROFILE, "max_tokens": 0}
    client = LLMClient(retries=0)
    client._http_complete(profile, "secret", [{"role": "user", "content": "分析"}], "markdown", 10)

    assert "max_tokens" not in captured["body"]
