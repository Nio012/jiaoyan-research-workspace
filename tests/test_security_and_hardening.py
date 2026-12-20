"""Security & reliability regression tests covering P0/P1 audit fixes."""
from __future__ import annotations

import ast
import http.client
import json
import os
import re
import threading
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from advisor.connectors import research_mcp
from advisor.llm.llm_client import LLMClient, LLMError, RetriableLLMError
from advisor.llm.prompt_logger import PromptLogger
from advisor.repositories import PromptLogRepository
from advisor.web.data_freshness import SHANGHAI, overseas_window_start
from advisor.web.db import ResearchDatabase
from advisor.web.jobs import DataJobManager
from advisor.web.report_generation import ReportGenerationService
from advisor.web.secrets import MemorySecretStore
from advisor.web.server import AdvisorRequestHandler, AdvisorWebApp, load_project_env


def _start_test_server(tmp_path: Path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    app = AdvisorWebApp(tmp_path, db=db, secrets=MemorySecretStore())
    server = ThreadingHTTPServer(("127.0.0.1", 0), AdvisorRequestHandler)
    server.app = app  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, app


def test_http_host_origin_csrf_and_content_type_guards(tmp_path: Path):
    server, app = _start_test_server(tmp_path)
    port = server.server_address[1]
    try:
        # 1. Invalid Host header (DNS rebinding) rejected with 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/health", headers={"Host": "evil.rebind.example:8765"})
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # 2. Cross-site Origin rejected with 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example"})
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # 3. Valid GET / injects csrf-token meta tag matching app.csrf_token
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        m = re.search(r'<meta name="csrf-token" content="([a-f0-9]+)">', html)
        assert m and m.group(1) == app.csrf_token
        conn.close()

        # 4. POST without CSRF token rejected with 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/ideas",
            body=json.dumps({"title": "x", "content": "y"}),
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403
        conn.close()

        # 5. POST with valid CSRF token but text/plain Content-Type rejected with 415
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/ideas",
            body=json.dumps({"title": "x", "content": "y"}),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "text/plain",
                "X-CSRF-Token": app.csrf_token,
            },
        )
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 415
        conn.close()

        # 6. POST with valid Host + CSRF + application/json succeeds (201)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/ideas",
            body=json.dumps({"title": "安全测试观点", "content": "验证通过"}),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-CSRF-Token": app.csrf_token,
            },
        )
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 201
        assert data["title"] == "安全测试观点"
        conn.close()
    finally:
        server.shutdown()
        server.server_close()


def test_load_project_env_loads_dotenv_without_overriding_explicit_env(tmp_path: Path, monkeypatch):
    (tmp_path / ".env").write_text("TEST_ADVISOR_A=from_dotenv\nTEST_ADVISOR_B=from_dotenv\n", encoding="utf-8")
    monkeypatch.delenv("TEST_ADVISOR_A", raising=False)
    monkeypatch.setenv("TEST_ADVISOR_B", "from_explicit_env")

    load_project_env(tmp_path)

    assert os.environ["TEST_ADVISOR_A"] == "from_dotenv"
    assert os.environ["TEST_ADVISOR_B"] == "from_explicit_env"


def test_research_database_has_zero_duplicate_methods():
    web_dir = Path(__file__).resolve().parents[1] / "src" / "advisor" / "web"
    db_files = sorted(web_dir.glob("db*.py"))
    assert len(db_files) >= 5
    seen_across_mixins: dict[str, list[str]] = {}
    for file_path in db_files:
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                names = [item.name for item in node.body if isinstance(item, ast.FunctionDef)]
                dups = [name for name in set(names) if names.count(name) > 1]
                assert dups == [], f"{file_path.name}:{node.name} has duplicate methods: {dups}"
                for name in names:
                    if not name.startswith("__"):
                        seen_across_mixins.setdefault(name, []).append(f"{file_path.name}:{node.name}")
    cross_dups = {k: v for k, v in seen_across_mixins.items() if len(v) > 1}
    assert cross_dups == {}, f"Cross-mixin duplicate methods detected: {cross_dups}"


def test_llm_client_refuses_silent_mock_when_api_key_missing():
    client = LLMClient(retries=0)
    profile = {"provider_type": "openai", "api_style": "openai_chat", "base_url": "https://example.com/v1", "model": "gpt-test"}
    with pytest.raises(LLMError, match="未配置模型 API Key"):
        client.complete(profile, None, [{"role": "user", "content": "test"}])


def test_llm_client_does_not_retry_generic_runtime_error_and_logs_retriable_attempts(tmp_path: Path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    repo = PromptLogRepository(db)
    attempts = 0

    def bug_transport(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("internal bug should not retry")

    client = LLMClient(logger=PromptLogger(repo), transport=bug_transport, retries=2)
    profile = {"provider_type": "openai", "api_style": "openai_chat", "base_url": "https://example.com/v1", "model": "gpt-test"}
    with pytest.raises(LLMError):
        client.complete(profile, "sk-12345678", [{"role": "user", "content": "hi"}])
    assert attempts == 1

    # Retriable error should retry and log intermediate attempt
    retry_attempts = 0

    def flaky_transport(*args, **kwargs):
        nonlocal retry_attempts
        retry_attempts += 1
        if retry_attempts == 1:
            raise RetriableLLMError("429 rate limited", retry_after=0.0)
        return "成功恢复", {"total_tokens": 10}

    client2 = LLMClient(logger=PromptLogger(repo), transport=flaky_transport, retries=2)
    text, _ = client2.complete(profile, "sk-12345678", [{"role": "user", "content": "hi"}])
    assert text == "成功恢复"
    assert retry_attempts == 2
    statuses = [row["status"] for row in repo.list_recent(10)]
    assert "retry_failed" in statuses
    assert "completed" in statuses


def test_job_manager_recovers_stale_running_jobs_on_restart(tmp_path: Path):
    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    job = db.create_job("indexes", 1)
    db.update_job(job["id"], status="running", message="模拟异常中断前运行中")

    manager = DataJobManager(tmp_path, db, MemorySecretStore())
    recovered_job = db.get_job(job["id"])
    assert recovered_job is not None
    assert recovered_job["status"] == "aborted"
    assert manager.recover_stale_jobs() == 0


def test_overseas_window_excludes_us_market_holidays():
    # 2026-11-26 is US Thanksgiving (Thursday, NYSE closed); 2026-11-27 08:30 Shanghai is 2026-11-26 19:30 NY.
    # Window start MUST fall back to Wednesday 2026-11-25 16:00 NY (2026-11-26 05:00 Shanghai), NOT Thanksgiving!
    shanghai_morning = datetime(2026, 11, 27, 8, 30, tzinfo=SHANGHAI)
    start = overseas_window_start(shanghai_morning)
    assert start == datetime(2026, 11, 26, 5, 0, tzinfo=SHANGHAI)


def test_optional_research_cache_marks_stale_files_explicitly(tmp_path: Path):
    processed = tmp_path / "data_cache" / "processed"
    processed.mkdir(parents=True)
    stale_file = processed / "macro_policy_old.json"
    stale_file.write_text(json.dumps({"fetched_at": "2026-01-01T10:00:00+08:00", "summary": "旧政策"}), encoding="utf-8")

    db = ResearchDatabase(tmp_path / "advisor.sqlite3")
    svc = ReportGenerationService(tmp_path, db, MemorySecretStore())
    out = svc._optional_research_cache(now=datetime(2026, 6, 22, 9, 0, tzinfo=SHANGHAI))
    assert out["macro"]["_freshness_status"] == "stale"
    assert "2026-01-01" in out["macro"]["_data_date"]


def test_mcp_discover_prioritizes_explicit_env_over_local_config(tmp_path: Path, monkeypatch):
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True)
    (codex_dir / "config.toml").write_text(
        '[mcp_servers."fuyao-a-share"]\nurl = "https://old.example/mcp"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("FUYAO_API_KEY", "env-priority-key-999")
    conns = research_mcp.discover(home=tmp_path, use_cache=False)
    assert conns["fuyao-a-share"]["headers"]["X-api-key"] == "env-priority-key-999"
    assert conns["fuyao-a-share"]["url"] == "https://fuyao.aicubes.cn/mcp/a-share"
