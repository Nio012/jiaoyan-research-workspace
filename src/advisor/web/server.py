from __future__ import annotations

import argparse
import hmac
import json
import mimetypes
import os
import secrets as stdlib_secrets
import threading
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
from advisor.web.routes import ApiError, LARGE_BODY_POST_PATHS, dispatch_route
from advisor.web.secrets import KeychainSecretStore, default_secret_store
from advisor.web.stock_deep_dive import StockDeepDiveService, normalize_stock_code
from advisor.web.research_sessions import ResearchSessionService, question_coverage
from advisor.web.research_evidence import freeze_documents
from advisor.web.multi_source import MultiSourceResearchProvider
from advisor.llm.agy_cli import is_keyless_profile
from advisor.web.data_freshness import normalize_refresh_mode
from advisor.web.decision_overview import (
    build_decision_overview,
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
                                db=self.db,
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
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        try:
            result = dispatch_route("GET", path, app=self.app, query=query)
            if result is not None:
                status, payload = result
                return self._json(payload, status)
            if path.startswith("/api/"):
                return self._error("API 路径不存在", 404)
            return self._static(path)
        except ApiError as exc:
            self._error(exc.message, exc.status)
        except Exception as exc:
            self._error(str(exc), 500)

    def do_POST(self) -> None:
        if not self._check_security(require_csrf=True):
            return
        path = urlparse(self.path).path
        try:
            max_size = 50_000_000 if path in LARGE_BODY_POST_PATHS else 2_000_000
            body = self._body(max_size)
            result = dispatch_route("POST", path, app=self.app, body=body)
            if result is None:
                return self._error("API 路径不存在", 404)
            status, payload = result
            return self._json(payload, status)
        except ApiError as exc:
            self._error(exc.message, exc.status)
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
            result = dispatch_route("PUT", path, app=self.app, body=body)
            if result is None:
                return self._error("API 路径不存在", 404)
            status, payload = result
            return self._json(payload, status)
        except ApiError as exc:
            self._error(exc.message, exc.status)
        except PermissionError as exc:
            self._error(str(exc), 415)
        except Exception as exc:
            self._error(str(exc), 400)

    def do_DELETE(self) -> None:
        if not self._check_security(require_csrf=True):
            return
        path = urlparse(self.path).path
        try:
            result = dispatch_route("DELETE", path, app=self.app)
            if result is None:
                return self._error("API 路径不存在", 404)
            status, payload = result
            return self._json(payload, status)
        except ApiError as exc:
            self._error(exc.message, exc.status)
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
