from __future__ import annotations

import argparse
import hmac
import json
import mimetypes
import os
import re
import secrets as stdlib_secrets
import threading
import time
import urllib.request
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from advisor.connectors.eastmoney_connector import EastmoneyConnector
from advisor.llm import LLMClient, PromptLogger
from advisor.repositories import PromptLogRepository
from advisor.web.attribution import AttributionService
from advisor.web.db import ResearchDatabase
from advisor.web.industry_chain import IndustryChainService
from advisor.web.information_collection import AStockDataProvider, EastmoneyResearchProvider, InformationCollectionService
from advisor.web.llm import ChatService, LLMError
from advisor.web.jobs import DataJobManager
from advisor.web.report_generation import ReportGenerationService
from advisor.web.research_runs import ResearchRunOrchestrator
from advisor.web.secrets import KeychainSecretStore, default_secret_store
from advisor.web.stock_deep_dive import StockDeepDiveService, normalize_stock_code
from advisor.web.research_sessions import ResearchSessionService, question_coverage
from advisor.web.research_evidence import freeze_documents
from advisor.web.multi_source import MultiSourceResearchProvider
from advisor.connectors.research_mcp import connection_status
from advisor.connectors.fuyao_data_layer import fetch_macro_thermometer
from advisor.llm.agy_cli import is_keyless_profile
from advisor.web.data_freshness import normalize_refresh_mode
from advisor.web.decision_overview import (
    build_decision_overview,
    extract_briefing_file,
    refresh_overview_market_batches,
    synthesize_decision_overview,
)


PROJECT_ROOT = Path(__file__).resolve().parents[3]
STATIC_ROOT = Path(__file__).with_name("static")
ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class ConflictError(RuntimeError):
    """Raised when a duplicate concurrent pipeline or research run is requested (maps to HTTP 409)."""


def load_project_env(project_root: Path = PROJECT_ROOT) -> None:
    """Load `<project_root>/.env` into process environment without overriding explicit env vars."""
    env_path = Path(project_root) / ".env"
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path, override=False)
        return
    except Exception:
        pass
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, val)
    except OSError:
        return


class AdvisorWebApp:
    def __init__(self, project_root: Path = PROJECT_ROOT, db: ResearchDatabase | None = None, secrets=None):
        load_project_env(project_root)
        self.project_root = project_root
        self.csrf_token = stdlib_secrets.token_hex(32)
        self.db = db or ResearchDatabase(project_root / "data_cache" / "advisor_web.sqlite3")
        self.secrets = secrets or default_secret_store(project_root)
        self.sessions = ResearchSessionService(self.db)
        if not self.db.get_profile("codex-local"):
            self.db.save_profile({"id": "codex-local", "name": "Codex 本机分析", "provider_type": "codex_cli",
                "api_style": "codex_cli", "base_url": "", "model": "", "timeout": 600,
                "context_tokens": 200000, "max_tokens": 32000, "output_char_budget": 0})
        if not self.db.get_profile("agy-local"):
            self.db.save_profile({"id": "agy-local", "name": "Antigravity 本机分析", "provider_type": "agy_cli",
                "api_style": "agy_cli", "base_url": "", "model": "gemini-4-neon-high", "timeout": 600,
                "context_tokens": 200000, "max_tokens": 32000, "output_char_budget": 0})
        if not self.db.get_profile("gemini-api"):
            self.db.save_profile({"id": "gemini-api", "name": "Gemini 官方 API", "provider_type": "gemini",
                "api_style": "openai_chat", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "model": "gemini-2.5-pro", "timeout": 300, "context_tokens": 200000,
                "max_tokens": 16000, "output_char_budget": 50000})
        self.prompt_log_repository = PromptLogRepository(self.db)
        self.llm_client = LLMClient(logger=PromptLogger(self.prompt_log_repository))
        self.llm_client.supports_mock_fallback = False
        self.chat = ChatService(self.db, self.secrets, project_root, client=self.llm_client)
        self.reports = ReportGenerationService(project_root, self.db, self.secrets, client=self.llm_client)
        self.stocks = StockDeepDiveService(project_root, self.db, self.secrets, client=self.llm_client)
        self.industry = IndustryChainService(project_root, self.db, self.secrets, client=self.llm_client)
        self.attribution = AttributionService(project_root, self.db, self.secrets, client=self.llm_client)
        self.jobs = DataJobManager(project_root, self.db, self.secrets)
        self._research_threads: dict[str, threading.Thread] = {}
        self._research_lock = threading.Lock()
        self._pipeline_threads: dict[str, threading.Thread] = {}
        self._pipeline_lock = threading.Lock()
        for run in self.db.list_research_runs(limit=30):
            if run.get("status") in {"queued", "running"}:
                self.db.update_research_run(
                    run["id"],
                    status="failed",
                    stage="failed",
                    error_message="服务重启前任务被中断，请重新点击生成",
                    finished_at=datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
                )
        self.db.recover_stale_full_pipeline_runs()
        try:
            self.db.prune_prompt_logs(retention_days=30)
        except Exception:
            pass
        self.db.sync_reports(project_root)

    def _research_spec(self, module: str, body: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
        if module not in {"stock", "industry", "premarket"}:
            raise ValueError("研究模块仅支持 stock、industry 或 premarket")
        profile_id = str(body.get("profile_id") or "")
        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("模型配置不存在或未启用")
        if module == "stock":
            stock_code = normalize_stock_code(str(body.get("stock_code") or "").strip())
            if not stock_code:
                raise ValueError("股票代码不能为空")
            subject = {"stock_code": stock_code, "stock_name": str(body.get("stock_name") or stock_code).strip()}
        elif module == "industry":
            chain_name = str(body.get("chain_name") or "").strip()
            if not chain_name:
                raise ValueError("产业链名称不能为空")
            subject = {"chain_name": chain_name}
        else:
            subject = {
                "target_date": str(body.get("target_date") or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat())
            }
        return subject, profile_id, str(profile.get("model") or "")

    def _collector_for(self, module: str, *, refresh_mode: str = "smart") -> InformationCollectionService:
        mode = normalize_refresh_mode(refresh_mode)
        providers: dict[str, Any] = {}
        if module == "stock":
            stock_cache = self.project_root / "data_cache" / "raw" / "stock_sections"
            providers["a_stock_data"] = MultiSourceResearchProvider(
                AStockDataProvider(
                    self.stocks.stock_data_connector,
                    cache_root=stock_cache,
                    refresh_mode=mode,
                )
            )
        else:
            api_key = self.secrets.get_data_source("eastmoney")
            connector = EastmoneyConnector(api_key=api_key, timeout=30) if api_key else None
            providers["eastmoney_research"] = EastmoneyResearchProvider(
                self.project_root,
                connector,
                refresh_mode=mode,
            )
        if module != "stock":
            providers["eastmoney_research"] = MultiSourceResearchProvider(providers.get("eastmoney_research"))
        return InformationCollectionService(self.db, providers=providers)

    def _execute_research(self, module: str, body: dict[str, Any], run_id: str = "") -> dict[str, Any]:
        subject, profile_id, model_name = self._research_spec(module, body)
        body = dict(body)
        body["research_mode"] = "unified"
        body["depth"] = "unified"
        entity = str(subject.get("stock_code") or subject.get("chain_name") or subject.get("target_date"))
        session_id = str(body.get("session_id") or "")
        if not session_id:
            session_id = self.sessions.create(module, entity, entity + " 研究")["id"]
        self.sessions.snapshot(session_id, module, entity)  # Reject cross-subject reuse before changing questions.
        if str(body.get("focus") or "").strip():
            self.sessions.add_question(session_id, str(body["focus"]))
        context = self.sessions.snapshot(session_id, module, entity)
        body["session_id"] = session_id
        context_items = [{"requirement_key": "research.context", "data_type": "研究问题与讨论版本", "normalized_payload": context}]
        if module == "stock":
            documents = freeze_documents(self.stocks._cninfo_cache(entity), self.project_root / "data_cache" / "research_evidence")
            context_items.append({"requirement_key": "research.documents", "data_type": "封存的个股补充资料",
                "normalized_payload": documents})
        body["_context_items"] = context_items
        refresh_mode = normalize_refresh_mode(body.get("refresh_mode"), force=bool(body.get("force_refresh")))
        try:
            collector = self._collector_for(module, refresh_mode=refresh_mode)
        except TypeError:
            collector = self._collector_for(module)
        orchestrator = ResearchRunOrchestrator(self.db, collector)

        def analyze(request: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
            if module == "stock":
                report = self.stocks.generate_from_snapshot(request, snapshot)
            elif module == "industry":
                report = self.industry.generate_from_snapshot(request, snapshot)
            else:
                report = self.reports.generate_from_snapshot(str(request.get("profile_id") or profile_id), snapshot)
            markdown = str(report.get("report_markdown") or report.get("markdown_content") or "")
            self.sessions.record_report(session_id, str(report.get("id") or ""), snapshot["id"], markdown)
            report["_question_gaps"] = any(q["status"] == "unanswered" for q in question_coverage(markdown, context))
            return report

        return orchestrator.execute(
            run_id=run_id,
            module=module,
            subject=subject,
            request_payload=dict(body),
            profile_id=profile_id,
            model_name=model_name,
            analysis_callback=analyze,
        )

    def _research_thread_target(self, run_id: str, module: str, body: dict[str, Any]) -> None:
        try:
            self._execute_research(module, body, run_id=run_id)
        except Exception as exc:
            self.db.update_research_run(
                run_id, status="failed", stage="failed", error_message=str(exc), finished_at=datetime.now().isoformat(timespec="seconds")
            )
        finally:
            with self._research_lock:
                self._research_threads.pop(run_id, None)

    def start_research_run(self, module: str, body: dict[str, Any]) -> dict[str, Any]:
        subject, profile_id, model_name = self._research_spec(module, body)
        run = self.db.create_research_run(
            module=module,
            subject=subject,
            request_payload=dict(body),
            profile_id=profile_id,
            model_name=model_name,
        )
        thread = threading.Thread(
            target=self._research_thread_target,
            args=(run["id"], module, dict(body)),
            daemon=True,
            name=f"research-{module}-{run['id'][:8]}",
        )
        with self._research_lock:
            self._research_threads[run["id"]] = thread
        thread.start()
        return run

    def _load_report_for_run(self, module: str, run: dict[str, Any]) -> dict[str, Any] | None:
        report_id = str(run.get("report_id") or "")
        if not report_id:
            return None
        if module == "stock":
            return self.db.get_stock_deep_dive_report(report_id)
        if module == "industry":
            return self.db.get_industry_chain_report(report_id)
        return self.db.get_report(int(report_id)) if report_id.isdigit() else None

    def start_and_wait_research_run(
        self,
        module: str,
        body: dict[str, Any],
        *,
        max_wait_seconds: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        """Unified async execution for legacy /generate endpoints with bounded wait (max 30s -> HTTP 202)."""
        run = self.start_research_run(module, body)
        run_id = run["id"]
        with self._research_lock:
            thread = self._research_threads.get(run_id)
        if thread is not None and max_wait_seconds > 0:
            thread.join(timeout=max_wait_seconds)
        latest = self.db.get_research_run(run_id) or run
        status = str(latest.get("status") or "")
        if status == "failed":
            raise ValueError(str(latest.get("error_message") or "研究运行失败"))
        if status == "completed":
            report = self._load_report_for_run(module, latest)
            if not report:
                raise RuntimeError("研究运行完成，但未找到生成报告")
            payload: dict[str, Any] = {"run": latest, "report": report}
            if module == "stock":
                payload["stock_reports"] = self.db.list_stock_deep_dive_reports()
            elif module == "industry":
                payload["industry_reports"] = self.db.list_industry_chain_reports()
            else:
                payload["reports"] = self.db.list_reports()
            return 201, payload
        # Still running past wait cap -> release HTTP worker immediately with 202 + poll_url
        return 202, {
            "run": latest,
            "status": "accepted",
            "poll_url": f"/api/research-runs/{run_id}",
            "message": f"研究任务已在后台运行（超过 {int(max_wait_seconds)} 秒等待上限），请轮询 poll_url 获取进度与报告",
        }

    def run_research_sync(self, module: str, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        run = self._execute_research(module, body)
        if run.get("status") == "failed":
            raise ValueError(str(run.get("error_message") or "研究运行失败"))
        report = self._load_report_for_run(module, run)
        if not report:
            raise RuntimeError("研究运行完成，但未找到生成报告")
        return run, report

    def start_full_pipeline_run(
        self,
        *,
        profile_id: str,
        focus: str = "",
        include_premarket: bool = False,
        refresh_mode: str = "smart",
    ) -> dict[str, Any]:
        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("所选推理模型不存在或未启用")
        # N3: Pre-check API key for non-keyless models before creating a background run
        if (
            not is_keyless_profile(profile)
            and not self.secrets.has(profile_id)
            and not getattr(self.llm_client, "supports_mock_fallback", False)
        ):
            raise ValueError(f"所选模型「{profile.get('name') or profile_id}」尚未保存 API Key，请先在模型设置页配置")
        mode = normalize_refresh_mode(refresh_mode)
        # N1: Concurrent deduplication & thread cleanup
        with self._pipeline_lock:
            for rid, thread in list(self._pipeline_threads.items()):
                if not thread.is_alive():
                    self._pipeline_threads.pop(rid, None)
            active = [r for r in self.db.list_full_pipeline_runs(limit=10) if r.get("status") in {"queued", "running"}]
            if active:
                raise ConflictError(f"已有全量推演任务正在运行（{active[0]['id']}），请等待其完成后再发起")
            # P1-#10: Persist actual include_premarket value honestly
            run = self.db.create_full_pipeline_run(
                profile_id=profile_id,
                include_premarket=bool(include_premarket),
                step_total=3,
            )
            run_id = run["id"]

            def worker() -> None:
                warnings: list[str] = []
                step_total = 3
                mode_label = {
                    "smart": "智能分层（收盘复用 · 新闻必刷）",
                    "news_only": "仅刷实时新闻（极速推演）",
                    "force_all": "强制全量重刷",
                }.get(mode, mode)
                try:
                    self.db.update_full_pipeline_run(
                        run_id,
                        step_index=1,
                        step_total=step_total,
                        stage_label=f"步骤 1/3：[{mode_label}] 刷新双温度计、ETF 资金流与实时政策快讯…",
                    )
                    try:
                        build_decision_overview(self.db, self.project_root, refresh_mode=mode)
                    except Exception as exc:
                        warnings.append(f"实时数据刷新部分异常：{exc}")

                    premarket_id = ""
                    batch_summary: dict[str, Any] = {}
                    self.db.update_full_pipeline_run(
                        run_id,
                        step_index=2,
                        step_total=step_total,
                        stage_label=f"步骤 2/3：[{mode_label}] 校验 55 行业轮换、海外映射并重拉国际实时新闻…",
                        warnings_json=json.dumps(warnings, ensure_ascii=False),
                    )
                    try:
                        if include_premarket:
                            _prun, preport = self.run_research_sync(
                                "premarket",
                                {"profile_id": profile_id, "research_mode": "standard", "refresh_mode": mode},
                            )
                            premarket_id = str(preport.get("id") or "")
                        else:
                            batch_summary = refresh_overview_market_batches(
                                self.project_root,
                                self.secrets,
                                refresh_mode=mode,
                            )
                            if batch_summary.get("errors"):
                                warnings.extend(batch_summary["errors"])
                    except Exception as exc:
                        warnings.append(f"行业/海外/国际新闻更新部分未完成（已继续执行综合研判）：{exc}")

                    batch_note = f"（{batch_summary['summary']}）" if batch_summary.get("summary") else ""
                    self.db.update_full_pipeline_run(
                        run_id,
                        step_index=3,
                        step_total=step_total,
                        stage_label=f"步骤 3/3：聚合宏观、行业轮换、海外映射、实时新闻与外部研报，生成统一综合研判…{batch_note}",
                        premarket_report_id=premarket_id,
                        warnings_json=json.dumps(warnings, ensure_ascii=False),
                    )
                    synth = synthesize_decision_overview(
                        db=self.db,
                        secrets=self.secrets,
                        client=self.llm_client,
                        project_root=self.project_root,
                        profile_id=profile_id,
                        user_focus=focus,
                        refresh_mode=mode,
                        batch_refresh_summary=batch_summary,
                    )
                    self.db.update_full_pipeline_run(
                        run_id,
                        status="completed",
                        step_index=step_total,
                        step_total=step_total,
                        stage_label=f"全量推演已完成{batch_note}",
                        premarket_report_id=premarket_id,
                        synthesis_id=str(synth.get("id") or ""),
                        warnings_json=json.dumps(warnings, ensure_ascii=False),
                        finished_at=datetime.now().isoformat(timespec="seconds"),
                    )
                except Exception as exc:
                    self.db.update_full_pipeline_run(
                        run_id,
                        status="failed",
                        stage_label="全量推演失败",
                        error_message=str(exc),
                        warnings_json=json.dumps(warnings, ensure_ascii=False),
                        finished_at=datetime.now().isoformat(timespec="seconds"),
                    )
                finally:
                    with self._pipeline_lock:
                        self._pipeline_threads.pop(run_id, None)

            thread = threading.Thread(target=worker, daemon=True, name=f"full-pipeline-{run_id[:8]}")
            self._pipeline_threads[run_id] = thread
            thread.start()
        return run

    def profiles_safe(self) -> list[dict[str, Any]]:
        profiles = self.db.list_profiles()
        for profile in profiles:
            profile["key_present"] = False if is_keyless_profile(profile) else self.secrets.has(profile["id"])
        return profiles

    def bootstrap(self) -> dict[str, Any]:
        return {
            "reports": self.db.list_reports(), "profiles": self.profiles_safe(),
            "research_sessions": self.sessions.list(),
            "stock_reports": self.db.list_stock_deep_dive_reports(),
            "industry_reports": self.db.list_industry_chain_reports(),
            "trades": self.db.list_trade_records(),
            "attributions": self.db.list_trade_attributions(),
            "conversations": self.db.list_conversations(), "ideas": self.db.list_ideas(),
            "pipeline": self.db.pipeline_status(self.project_root),
            "datasources": {"eastmoney": {"key_present": self.secrets.has_data_source("eastmoney")}},
            "settings": {"report_profile_id": self.db.get_setting("report_profile_id")},
            "research_runs": self.db.list_research_runs(),
        }


class AdvisorRequestHandler(BaseHTTPRequestHandler):
    server_version = "AShareAdvisor/0.2"

    @property
    def app(self) -> AdvisorWebApp:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:
        return

    def _json(self, data: Any, status: int = 200) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers(); self.wfile.write(payload)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"error": message}, status)

    @staticmethod
    def _extract_hostname(host_value: str) -> str:
        raw = (host_value or "").strip().lower()
        if not raw:
            return ""
        if raw.startswith("["):
            end = raw.find("]")
            return raw[1:end] if end != -1 else ""
        return raw.split(":", 1)[0]

    def _check_security(self, *, require_csrf: bool = False) -> bool:
        # 1. Host header whitelist (blocks DNS rebinding)
        host_header = self.headers.get("Host") or ""
        hostname = self._extract_hostname(host_header)
        if hostname not in ALLOWED_LOCAL_HOSTS:
            self._error("禁止非本地 Host 访问（防 DNS 重绑定）", 403)
            return False

        # 2. Cross-site Origin / Sec-Fetch-Site check
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            origin_host = (urlparse(origin).hostname or "").lower()
            if origin_host not in ALLOWED_LOCAL_HOSTS:
                self._error("拒绝跨站 Origin 请求", 403)
                return False
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site == "cross-site" and urlparse(self.path).path.startswith("/api/"):
            self._error("拒绝跨站 API 请求", 403)
            return False

        # 3. Per-process CSRF token for all state-changing HTTP methods
        if require_csrf:
            supplied = (self.headers.get("X-CSRF-Token") or "").strip()
            expected = getattr(self.app, "csrf_token", "")
            if not expected or not hmac.compare_digest(supplied, expected):
                self._error("缺少或无效的 CSRF 校验令牌，请刷新页面后重试", 403)
                return False
        return True

    def _body(self, max_size: int = 2_000_000) -> dict[str, Any]:
        size = int(self.headers.get("Content-Length") or 0)
        if size > max_size:
            raise ValueError("请求体过大")
        if not size:
            return {}
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise PermissionError("仅接受 Content-Type: application/json 请求")
        data = json.loads(self.rfile.read(size).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return data

    def _static(self, request_path: str) -> None:
        relative = "index.html" if request_path in {"/", ""} else request_path.lstrip("/")
        target = (STATIC_ROOT / relative).resolve()
        if STATIC_ROOT.resolve() not in target.parents and target != STATIC_ROOT.resolve():
            self.send_error(HTTPStatus.FORBIDDEN); return
        if not target.exists() or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND); return
        content = target.read_bytes()
        cache_control = "no-cache"
        if target.name == "index.html":
            html = content.decode("utf-8")
            meta_tag = f'  <meta name="csrf-token" content="{self.app.csrf_token}">\n'
            if "</head>" in html and 'name="csrf-token"' not in html:
                html = html.replace("</head>", meta_tag + "</head>", 1)
            content = html.encode("utf-8")
            cache_control = "no-store"
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(200); self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith(("text/", "application/javascript")) else mime)
        self.send_header("Content-Length", str(len(content))); self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff"); self.end_headers(); self.wfile.write(content)

    def do_GET(self) -> None:
        if not self._check_security(require_csrf=False):
            return
        parsed = urlparse(self.path); path, query = parsed.path, parse_qs(parsed.query)
        try:
            if path == "/api/health":
                return self._json({"ok": True, "service": "a-share-research-advisor"})
            if path == "/api/etf/status":
                etf_url = os.environ.get("ETF_DASHBOARD_URL", "http://127.0.0.1:8766").rstrip("/")
                online = False
                detail = ""
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open(f"{etf_url}/api/health", timeout=0.8) as resp:
                        online = resp.status == 200
                except Exception as exc:
                    detail = str(exc)
                return self._json({"online": online, "url": etf_url, "embed_url": f"{etf_url}/?embed=1", "detail": detail})
            if path == "/api/bootstrap":
                return self._json(self.app.bootstrap())
            if path == "/api/overview":
                force = (query.get("refresh") or ["0"])[0] in {"1", "true", "yes"}
                refresh_mode = (query.get("refresh_mode") or [""])[0]
                auto_rot = os.environ.get("ADVISOR_DATA_MODE", "").lower() != "mock"
                return self._json(
                    build_decision_overview(
                        self.app.db,
                        self.app.project_root,
                        force_refresh=force,
                        refresh_mode=refresh_mode or None,
                        auto_refresh_rotation=auto_rot,
                    )
                )
            if path == "/api/macro/thermometer":
                force = (query.get("refresh") or ["0"])[0] in {"1", "true", "yes"}
                refresh_mode = (query.get("refresh_mode") or [""])[0]
                return self._json(
                    fetch_macro_thermometer(
                        force=force,
                        refresh_mode=refresh_mode or None,
                        db=self.app.db,
                        project_root=self.app.project_root,
                    )
                )
            match = re.fullmatch(r"/api/overview/full-runs/([a-f0-9]+)", path)
            if match:
                run = self.app.db.get_full_pipeline_run(match.group(1))
                return self._json(run) if run else self._error("推演任务不存在", 404)
            if path == "/api/briefings":
                return self._json(self.app.db.list_briefings())
            if path == "/api/catalysts":
                return self._json(self.app.db.list_catalysts())
            if path == "/api/watchlist":
                return self._json(self.app.db.list_watchlist())
            if path == "/api/pipeline":
                return self._json({
                    "pipeline": self.app.db.pipeline_status(self.app.project_root),
                    "datasources": {"eastmoney": {"key_present": self.app.secrets.has_data_source("eastmoney")}},
                    "research_runs": self.app.db.list_research_runs(),
                })
            if path == "/api/reports":
                return self._json(self.app.db.list_reports((query.get("q") or [""])[0], (query.get("frequency") or [""])[0]))
            if path == "/api/research-runs":
                return self._json(self.app.db.list_research_runs())
            match = re.fullmatch(r"/api/research-runs/([a-f0-9]+)", path)
            if match:
                run = self.app.db.get_research_run(match.group(1))
                return self._json(run) if run else self._error("研究运行不存在", 404)
            match = re.fullmatch(r"/api/reports/(\d+)", path)
            if match:
                report = self.app.db.get_report(int(match.group(1)))
                return self._json(report) if report else self._error("报告不存在", 404)
            if path == "/api/research-sessions":
                return self._json(self.app.sessions.list())
            match = re.fullmatch(r"/api/research-sessions/([a-f0-9]+)", path)
            if match:
                session = self.app.sessions.get(match.group(1))
                session["messages"] = self.app.db.list_messages(session["conversation_id"], limit=1000)
                return self._json(session)
            if path == "/api/conversations":
                return self._json(self.app.db.list_conversations())
            match = re.fullmatch(r"/api/conversations/([a-f0-9]+)/messages", path)
            if match:
                return self._json(self.app.db.list_messages(match.group(1)))
            if path == "/api/ideas":
                return self._json(self.app.db.list_ideas((query.get("status") or [""])[0]))
            if path == "/api/profiles":
                return self._json(self.app.profiles_safe())
            if path == "/api/stocks/reports":
                return self._json(self.app.db.list_stock_deep_dive_reports((query.get("q") or [""])[0]))
            match = re.fullmatch(r"/api/stocks/reports/([a-f0-9]+)", path)
            if match:
                report = self.app.db.get_stock_deep_dive_report(match.group(1))
                return self._json(report) if report else self._error("个股报告不存在", 404)
            if path == "/api/industry/reports":
                return self._json(self.app.db.list_industry_chain_reports((query.get("q") or [""])[0]))
            match = re.fullmatch(r"/api/industry/reports/([a-f0-9]+)", path)
            if match:
                report = self.app.db.get_industry_chain_report(match.group(1))
                return self._json(report) if report else self._error("产业链报告不存在", 404)
            if path == "/api/attribution/trades":
                return self._json(self.app.db.list_trade_records())
            if path == "/api/attribution/reviews":
                return self._json(self.app.db.list_trade_attributions())
            if path == "/api/jobs":
                return self._json(self.app.db.list_jobs())
            if path.startswith("/api/"):
                return self._error("API 路径不存在", 404)
            return self._static(path)
        except Exception as exc:
            self._error(str(exc), 500)

    def do_POST(self) -> None:
        if not self._check_security(require_csrf=True):
            return
        path = urlparse(self.path).path
        try:
            body = self._body(50_000_000 if path in {"/api/stocks/documents/upload", "/api/briefings"} else 2_000_000)
            if path == "/api/research-sessions":
                module = str(body.get("module") or "stock")
                subject = str(body.get("subject") or "").strip()
                if module == "stock": subject = normalize_stock_code(subject)
                session = self.app.sessions.create(module, subject, str(body.get("title") or subject))
                if body.get("questions"):
                    session = self.app.sessions.set_questions(session["id"], list(dict.fromkeys([q["text"] for q in session["questions"]]+body["questions"])))
                return self._json(session, 201)
            match = re.fullmatch(r"/api/research-sessions/([a-f0-9]+)/chat", path)
            if match:
                session = self.app.sessions.get(match.group(1))
                content = str(body.get("content") or "").strip()
                if not content: raise ValueError("消息不能为空")
                if body.get("include_as_question", True):
                    self.app.sessions.add_question(session["id"], content)
                result = self.app.chat.send(content, str(body.get("profile_id") or ""), session["conversation_id"])
                result["session"] = self.app.sessions.get(session["id"])
                return self._json(result, 201)
            if path == "/api/research-runs":
                module = str(body.get("module") or "")
                request = body.get("request") if isinstance(body.get("request"), dict) else {
                    key: value for key, value in body.items() if key != "module"
                }
                return self._json(self.app.start_research_run(module, request), 202)
            if path == "/api/datasources/check":
                return self._json(connection_status())
            if path == "/api/stocks/documents/upload":
                return self._json(self.app.stocks.save_cninfo_upload(body), 201)
            if path == "/api/reports/generate":
                code, payload = self.app.start_and_wait_research_run("premarket", body)
                return self._json(payload, code)
            if path == "/api/reports/sync":
                return self._json({"result": self.app.db.sync_reports(self.app.project_root), "reports": self.app.db.list_reports()})
            if path == "/api/stocks/reports/generate":
                code, payload = self.app.start_and_wait_research_run("stock", body)
                return self._json(payload, code)
            if path == "/api/stocks/reports/import":
                code = normalize_stock_code(str(body.get("stock_code") or ""))
                name = str(body.get("stock_name") or code).strip()
                markdown = str(body.get("report_markdown") or "").strip()
                if not markdown:
                    raise ValueError("导入的报告 Markdown 不能为空")
                report_date = str(body.get("report_date") or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat())
                saved = self.app.db.save_stock_deep_dive_report({
                    "stock_code": code,
                    "stock_name": name,
                    "report_date": report_date,
                    "report_markdown": markdown,
                    "report_json": {
                        "research_mode": "unified",
                        "imported": True,
                        "source_note": str(body.get("source_note") or "Antigravity 深度研究导入"),
                        "generated_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
                    },
                    "source_list": [{"type": "imported_markdown", "note": str(body.get("source_note") or "Antigravity 深度研究导入")}],
                    "model_name": str(body.get("model_name") or "Antigravity v2.0"),
                    "prompt_version": "enterprise_fundamental_research-1.0",
                })
                return self._json({"report": saved, "stock_reports": self.app.db.list_stock_deep_dive_reports()}, 201)
            if path == "/api/overview/synthesize":
                profile_id = str(body.get("profile_id") or "")
                user_focus = str(body.get("focus") or "").strip()
                refresh_mode = normalize_refresh_mode(body.get("refresh_mode"), force=bool(body.get("force_refresh")))
                saved = synthesize_decision_overview(
                    db=self.app.db,
                    secrets=self.app.secrets,
                    client=self.app.llm_client,
                    project_root=self.app.project_root,
                    profile_id=profile_id,
                    user_focus=user_focus,
                    refresh_mode=refresh_mode,
                )
                return self._json({"synthesis": saved, "syntheses": self.app.db.list_overview_syntheses(limit=12)}, 201)
            if path == "/api/overview/full-run":
                run = self.app.start_full_pipeline_run(
                    profile_id=str(body.get("profile_id") or ""),
                    focus=str(body.get("focus") or "").strip(),
                    include_premarket=bool(body.get("include_premarket", False)),
                    refresh_mode=normalize_refresh_mode(body.get("refresh_mode"), force=bool(body.get("force_refresh"))),
                )
                return self._json(run, 202)
            if path == "/api/overview/omo":
                raw_inj = body.get("injection_yi")
                raw_mat = body.get("maturity_yi")
                if raw_inj in (None, "") or raw_mat in (None, ""):
                    raise ValueError("缺少必填参数：injection_yi（投放额）和 maturity_yi（到期额）均为必填数值")
                try:
                    inj = float(raw_inj)
                    mat = float(raw_mat)
                except (TypeError, ValueError) as exc:
                    raise ValueError("injection_yi 和 maturity_yi 必须为有效数字") from exc
                if inj < 0 or mat < 0 or inj > 50000 or mat > 50000:
                    raise ValueError("投放额与到期额须在 0–50000 亿元合理区间内")
                net = round(inj - mat, 2)
                rate = body.get("rate_pct")
                rate_val: float | None = None
                if rate not in (None, ""):
                    try:
                        rate_val = float(rate)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("rate_pct 必须为有效数字") from exc
                    if not (0.5 <= rate_val <= 5.0):
                        raise ValueError("逆回购利率 rate_pct 须在 0.5%–5.0% 合理区间内")
                omo_payload = {
                    "date": str(body.get("date") or datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat())[:10],
                    "injection_yi": round(inj, 2),
                    "maturity_yi": round(mat, 2),
                    "net_injection_yi": net,
                    "rate_pct": rate_val,
                    "headline": str(body.get("headline") or f"央行逆回购投放 {inj:.0f} 亿、到期 {mat:.0f} 亿，净{'投放' if net >= 0 else '回笼'} {abs(net):.0f} 亿"),
                    "source": str(body.get("source") or "手动/AI 校准"),
                }
                self.app.db.set_setting("pboc_omo_latest", json.dumps(omo_payload, ensure_ascii=False))
                refreshed = fetch_macro_thermometer(force=True, bypass_cooldown=True, db=self.app.db, project_root=self.app.project_root)
                return self._json({"omo": omo_payload, "macro": refreshed}, 201)
            if path == "/api/briefings":
                warnings: list[str] = []
                payload = dict(body)
                if payload.get("content_base64"):
                    extracted, warnings = extract_briefing_file(
                        str(payload.get("filename") or "briefing.txt"),
                        str(payload.get("content_base64") or ""),
                    )
                    payload["content_text"] = extracted
                    payload["original_filename"] = str(payload.get("filename") or "")
                    if not str(payload.get("title") or "").strip():
                        payload["title"] = Path(payload["original_filename"]).stem
                item = self.app.db.save_briefing(payload)
                return self._json({"item": item, "briefings": self.app.db.list_briefings(), "warnings": warnings}, 201)
            if path == "/api/catalysts":
                item = self.app.db.save_catalyst(body)
                return self._json({"item": item, "catalysts": self.app.db.list_catalysts()}, 201)
            if path == "/api/watchlist":
                if body.get("stock_code"):
                    body["stock_code"] = normalize_stock_code(str(body["stock_code"]))
                item = self.app.db.save_watchlist_item(body)
                return self._json({"item": item, "watchlist": self.app.db.list_watchlist()}, 201)
            if path == "/api/industry/reports/generate":
                code, payload = self.app.start_and_wait_research_run("industry", body)
                return self._json(payload, code)
            if path == "/api/attribution/trades":
                trade = self.app.attribution.save_trade(body)
                return self._json({"trade": trade, "trades": self.app.db.list_trade_records()}, 201)
            if path == "/api/attribution/reviews/generate":
                review = self.app.attribution.generate_review(body)
                return self._json({"review": review, "attributions": self.app.db.list_trade_attributions()}, 201)
            if path == "/api/profiles":
                profile = self.app.db.save_profile(body)
                profile["key_present"] = False if is_keyless_profile(profile) else self.app.secrets.has(profile["id"])
                return self._json(profile, 201)
            match = re.fullmatch(r"/api/profiles/([\w-]+)/key", path)
            if match:
                key = str(body.get("api_key") or "").strip()
                if not key:
                    return self._error("API Key 不能为空")
                self.app.secrets.set(match.group(1), key)
                return self._json({"saved": True, "key_present": True})
            if path == "/api/datasources/eastmoney/key":
                key = str(body.get("api_key") or "").strip()
                if not key:
                    return self._error("东方财富 API Key 不能为空")
                self.app.secrets.set_data_source("eastmoney", key)
                return self._json({"saved": True, "key_present": True})
            if path == "/api/jobs/start":
                return self._json(
                    self.app.jobs.start(
                        str(body.get("job_type") or ""),
                        bool(body.get("force")),
                        refresh_mode=body.get("refresh_mode"),
                    ),
                    202,
                )
            match = re.fullmatch(r"/api/jobs/([a-f0-9]+)/cancel", path)
            if match:
                return self._json(self.app.jobs.cancel(match.group(1)))
            if path == "/api/conversations":
                return self._json(self.app.db.create_conversation(str(body.get("title") or "新对话"), body.get("profile_id"), body.get("model")), 201)
            if path == "/api/chat":
                result = self.app.chat.send(str(body.get("content") or "").strip(), str(body.get("profile_id") or ""), body.get("conversation_id"))
                if body.get("save_as_idea"):
                    user_messages = self.app.db.list_messages(result["conversation_id"], limit=2)
                    source = user_messages[0] if user_messages else None
                    result["idea"] = self.app.db.save_idea({
                        "title": str(body.get("idea_title") or body.get("content") or "对话观点")[:60],
                        "content": str(body.get("content") or ""), "tags": body.get("idea_tags") or ["对话观点"],
                        "conviction": body.get("conviction", 3), "time_horizon": body.get("time_horizon", "中期"),
                        "source_conversation_id": result["conversation_id"], "source_message_id": source.get("id") if source else None,
                    })
                return self._json(result, 201)
            if path == "/api/ideas":
                return self._json(self.app.db.save_idea(body), 201)
            return self._error("API 路径不存在", 404)
        except PermissionError as exc:
            self._error(str(exc), 415)
        except ConflictError as exc:
            self._error(str(exc), 409)
        except (ValueError, LLMError, json.JSONDecodeError) as exc:
            self._error(str(exc), 400)
        except Exception as exc:
            self._error(str(exc), 500)

    def do_PUT(self) -> None:
        if not self._check_security(require_csrf=True):
            return
        path = urlparse(self.path).path
        try:
            body = self._body()
            session_match = re.fullmatch(r"/api/research-sessions/([a-f0-9]+)", path)
            if session_match:
                return self._json(self.app.sessions.set_questions(session_match.group(1), body.get("questions", [])))
            match = re.fullmatch(r"/api/profiles/([\w-]+)", path)
            if match:
                body["id"] = match.group(1)
                profile = self.app.db.save_profile(body)
                profile["key_present"] = False if is_keyless_profile(profile) else self.app.secrets.has(profile["id"])
                return self._json(profile)
            match = re.fullmatch(r"/api/catalysts/([\w-]+)", path)
            if match:
                item = self.app.db.save_catalyst(body, event_id=match.group(1))
                return self._json({"item": item, "catalysts": self.app.db.list_catalysts()})
            match = re.fullmatch(r"/api/briefings/([\w-]+)", path)
            if match:
                if "enabled" in body and len(body) == 1:
                    item = self.app.db.toggle_briefing(match.group(1), bool(body["enabled"]))
                else:
                    item = self.app.db.save_briefing(body, briefing_id=match.group(1))
                return self._json({"item": item, "briefings": self.app.db.list_briefings()})
            match = re.fullmatch(r"/api/ideas/(\d+)", path)
            if match:
                return self._json(self.app.db.save_idea(body, int(match.group(1))))
            return self._error("API 路径不存在", 404)
        except PermissionError as exc:
            self._error(str(exc), 415)
        except Exception as exc:
            self._error(str(exc), 400)

    def do_DELETE(self) -> None:
        if not self._check_security(require_csrf=True):
            return
        path = urlparse(self.path).path
        try:
            match = re.fullmatch(r"/api/reports/(\d+)", path)
            if match:
                result = self.app.reports.delete(int(match.group(1)))
                result["reports"] = self.app.db.list_reports()
                return self._json(result)
            match = re.fullmatch(r"/api/profiles/([\w-]+)/key", path)
            if match:
                return self._json({"deleted": self.app.secrets.delete(match.group(1)), "key_present": False})
            if path == "/api/datasources/eastmoney/key":
                return self._json({"deleted": self.app.secrets.delete_data_source("eastmoney"), "key_present": False})
            match = re.fullmatch(r"/api/catalysts/([\w-]+)", path)
            if match:
                return self._json({"deleted": self.app.db.delete_catalyst(match.group(1)), "catalysts": self.app.db.list_catalysts()})
            match = re.fullmatch(r"/api/watchlist/([\w.-]+)", path)
            if match:
                return self._json({"deleted": self.app.db.delete_watchlist_item(match.group(1)), "watchlist": self.app.db.list_watchlist()})
            match = re.fullmatch(r"/api/briefings/([\w-]+)", path)
            if match:
                return self._json({"deleted": self.app.db.delete_briefing(match.group(1)), "briefings": self.app.db.list_briefings()})
            self._error("API 路径不存在", 404)
        except ValueError as exc:
            self._error(str(exc), 404 if str(exc) == "报告不存在" else 400)
        except Exception as exc:
            self._error(str(exc), 500)


def run(host: str = "127.0.0.1", port: int = 8765, project_root: Path = PROJECT_ROOT) -> None:
    normalized_host = str(host or "127.0.0.1").strip().lower()
    if normalized_host not in ALLOWED_LOCAL_HOSTS:
        raise ValueError(f"出于本地安全边界限制，工作台仅允许绑定回环地址（{', '.join(sorted(ALLOWED_LOCAL_HOSTS))}），拒绝 --host={host}")
    app = AdvisorWebApp(project_root)
    server = ThreadingHTTPServer((normalized_host, port), AdvisorRequestHandler)
    server.app = app  # type: ignore[attr-defined]
    print(f"椒盐研究工作台已启动: http://{normalized_host}:{port}")
    print("按 Ctrl+C 停止。API Key 保存在 macOS Keychain，不写入 SQLite。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="椒盐研究本地工作台（仅支持本机回环绑定）")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        choices=sorted(ALLOWED_LOCAL_HOSTS),
        help="仅支持本地回环地址（127.0.0.1 / localhost / ::1）",
    )
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    run(args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
