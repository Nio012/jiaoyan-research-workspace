from __future__ import annotations

from advisor.web.research_sessions import snapshot_context, context_prompt, append_question_check
from advisor.web.research_evidence import EVIDENCE_RULES, verify_documents
from advisor.llm.agy_cli import is_keyless_profile

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from advisor.web.data_freshness import latest_current_processed, shanghai_now, window_start
from advisor.web.db import ResearchDatabase
from advisor.web.information_collection import snapshot_items_by_key, snapshot_provenance_table
from advisor.web.llm import LLMClient, LLMError, build_research_context


SHANGHAI = ZoneInfo("Asia/Shanghai")


class ReportGenerationService:
    def __init__(self, project_root: Path, db: ResearchDatabase, secrets, client: LLMClient | None = None):
        self.root, self.db, self.secrets = project_root, db, secrets
        self.client = client or LLMClient()

    @staticmethod
    def _now(value: datetime | None) -> datetime:
        if value is None:
            return datetime.now(SHANGHAI)
        if value.tzinfo is None:
            return value.replace(tzinfo=SHANGHAI)
        return value.astimezone(SHANGHAI)

    @staticmethod
    def _latest_json(folder: Path, pattern: str, required: bool = True) -> tuple[dict[str, Any], Path | None]:
        candidates = sorted(folder.glob(pattern), key=lambda path: path.stat().st_mtime, reverse=True)
        if not candidates:
            if required:
                raise ValueError("尚无可用行业聚合数据，请先运行行业 11 批")
            return {}, None
        try:
            return json.loads(candidates[0].read_text(encoding="utf-8")), candidates[0]
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"缓存文件无法读取: {candidates[0].name}") from exc

    @staticmethod
    def _current_market_json(
        folder: Path,
        pattern: str,
        job_type: str,
        label: str,
        now: datetime,
        required: bool = True,
    ) -> tuple[dict[str, Any], Path | None]:
        payload, path = latest_current_processed(folder, pattern, job_type, now)
        if not path and required:
            raise ValueError(f"请先重新抓取{label}行情：当前数据窗口没有可用于盘前推演的新数据")
        return payload, path

    def _market_json(
        self,
        folder: Path,
        pattern: str,
        job_type: str,
        label: str,
        now: datetime,
    ) -> tuple[dict[str, Any], Path | None]:
        payload, path = latest_current_processed(folder, pattern, job_type, now)
        if path:
            current = dict(payload)
            current["_freshness_status"] = "current"
            current["_freshness_label"] = "已更新"
            return current, path
        latest, latest_path = self._latest_json(folder, pattern, required=False)
        if latest_path:
            stale = dict(latest)
            stale["_freshness_status"] = "stale"
            stale["_freshness_label"] = "当前窗口未更新/参考最近缓存"
            stale["_freshness_note"] = f"{label}当前数据窗口没有新缓存，报告只能把最近缓存作为非当前参考。"
            return stale, latest_path
        return {
            "status": "数据缺失",
            "coverage": 0,
            "_freshness_status": "missing",
            "_freshness_label": "数据缺失/降级",
            "_freshness_note": f"{label}当前数据窗口无可用缓存。",
        }, None

    def _optional_research_cache(self, now: datetime | None = None) -> dict[str, Any]:
        processed = self.root / "data_cache" / "processed"
        current_now = shanghai_now(now)
        window_cutoff = window_start("geopolitics", current_now)
        result: dict[str, Any] = {}
        for label, patterns in {
            "macro": ("*macro*.json", "*policy*.json"),
            "news": ("*news*.json", "*announcement*.json"),
            "geopolitics": ("*geopolitical*.json", "*politic*.json"),
        }.items():
            candidates = [path for pattern in patterns for path in processed.glob(pattern)]
            if not candidates:
                result[label] = {"status": "数据缺失", "_freshness_status": "missing"}
                continue
            latest = max(candidates, key=lambda path: path.stat().st_mtime)
            try:
                raw_obj = json.loads(latest.read_text(encoding="utf-8"))
                payload = dict(raw_obj) if isinstance(raw_obj, dict) else {"data": raw_obj}
            except (OSError, json.JSONDecodeError):
                result[label] = {"status": "数据缺失", "_freshness_status": "missing", "reason": f"{latest.name} 无法读取"}
                continue
            ts_str = (
                payload.get("fetched_at")
                or payload.get("generated_at")
                or payload.get("updated_at")
                or payload.get("as_of")
                or payload.get("date")
            )
            data_dt: datetime | None = None
            if ts_str:
                try:
                    data_dt = shanghai_now(str(ts_str))
                except (TypeError, ValueError):
                    data_dt = None
            if data_dt is None:
                try:
                    data_dt = datetime.fromtimestamp(latest.stat().st_mtime, tz=SHANGHAI)
                except OSError:
                    data_dt = None
            is_current = data_dt is not None and data_dt >= window_cutoff
            data_date_str = data_dt.isoformat(timespec="seconds") if data_dt else "未知日期"
            payload["_source_file"] = latest.name
            payload["_data_date"] = data_date_str
            if is_current:
                payload["_freshness_status"] = "current"
                payload["_freshness_label"] = "当期有效缓存"
            else:
                payload["_freshness_status"] = "stale"
                payload["_freshness_label"] = "过期缓存（非当期）"
                payload["_freshness_note"] = (
                    f"{label} 缓存文件 {latest.name} 数据日期为 {data_date_str}，早于当期窗口 {window_cutoff.isoformat(timespec='seconds')}，"
                    "严禁冒充当期最新事实，仅作历史背景参考。"
                )
            result[label] = payload
        return result

    @staticmethod
    def _report_mode(now: datetime, overseas_available: bool) -> dict[str, Any]:
        if now.hour > 15 or (now.hour == 15 and now.minute >= 30):
            report_for = now.date() + timedelta(days=1)
            return {
                "report_mode": "明日盘前预推演",
                "report_for_date": report_for.isoformat(),
                "cutoff_at": datetime.combine(report_for, datetime.min.time(), tzinfo=SHANGHAI).replace(hour=9, minute=30).isoformat(timespec="seconds"),
                "post_open_data_used": False,
                "mode_note": "A股已收盘，可基于当日A股收盘数据预推演；若美股尚未收盘，海外映射降级。",
            }
        if now.hour < 9 or (now.hour == 9 and now.minute < 30):
            return {
                "report_mode": "正式盘前推演" if overseas_available else "降级盘前推演",
                "report_for_date": now.date().isoformat(),
                "cutoff_at": now.replace(hour=9, minute=30, second=0, microsecond=0).isoformat(timespec="seconds"),
                "post_open_data_used": False,
                "mode_note": "A股开盘前口径；缺失数据必须在前提表中降级说明。",
            }
        return {
            "report_mode": "盘中/盘后观察版",
            "report_for_date": now.date().isoformat(),
            "cutoff_at": now.isoformat(timespec="seconds"),
            "post_open_data_used": True,
            "mode_note": "当前已过A股开盘时间，不能冒充严格盘前推演。",
        }

    @staticmethod
    def _condition_row(name: str, status: str, timestamp: str, impact: str) -> str:
        return f"| {name} | {status} | {timestamp or '未标注'} | {impact} |"

    def _analysis_premise_table(
        self,
        generated: datetime,
        mode: dict[str, Any],
        indexes: dict[str, Any],
        industry: dict[str, Any],
        overseas: dict[str, Any],
        geopolitics: dict[str, Any],
        ideas_count: int,
    ) -> str:
        overseas_ready = bool(overseas.get("items"))
        geopolitics_ready = bool(geopolitics and geopolitics.get("status") != "数据缺失")
        indexes_freshness = str(indexes.get("_freshness_status") or "current")
        industry_freshness = str(industry.get("_freshness_status") or "current")
        overseas_freshness = str(overseas.get("_freshness_status") or ("current" if overseas_ready else "missing"))

        def status_text(name: str, payload: dict[str, Any], coverage_word: str = "覆盖率") -> str:
            freshness = str(payload.get("_freshness_status") or "current")
            coverage_value = payload.get("coverage")
            coverage_part = f"，{coverage_word} {float(coverage_value or 0):.1%}" if coverage_value not in (None, "") else ""
            if freshness == "current":
                if name == "A股六大指数" and float(coverage_value or 0) < 1:
                    return f"已更新但覆盖不足{coverage_part}"
                return f"已更新{coverage_part}"
            if freshness == "stale":
                return f"当前窗口未更新/参考最近缓存{coverage_part}"
            if name == "海外市场":
                return "未更新/降级"
            return "数据缺失/降级"

        rows = [
            self._condition_row("报告类型", str(mode["report_mode"]), generated.strftime("%Y-%m-%d %H:%M"), str(mode["mode_note"])),
            self._condition_row("A股六大指数", status_text("A股六大指数", indexes), str(indexes.get("data_as_of") or indexes.get("date") or indexes.get("status") or "数据缺失"), "缺失或非当前窗口时，市场状态判断降级，不得编造成已更新"),
            self._condition_row("行业轮换", status_text("行业轮换", industry), str(industry.get("data_as_of") or industry.get("date") or industry.get("status") or "数据缺失"), "覆盖不足或非当前窗口时不得称完整排名"),
            self._condition_row("海外市场", status_text("海外市场", overseas), str(overseas.get("date") or overseas.get("status") or "数据缺失"), "缺失时海外映射降级，不阻止基于A股收盘的预推演"),
            self._condition_row("国际政治新闻", "已更新" if geopolitics_ready else "未更新/降级", str(geopolitics.get("cutoff_at") or geopolitics.get("date") or geopolitics.get("status") or "数据缺失"), "缺失时地缘风险判断降级，不得补写成事实"),
            self._condition_row("用户观点记忆", f"已载入 {ideas_count} 条", generated.strftime("%Y-%m-%d %H:%M"), "仅作为待验证假设"),
            self._condition_row("是否使用A股开盘后信息", "是" if mode["post_open_data_used"] else "否", str(mode["cutoff_at"]), "若为是，则报告不得作为严格盘前推演"),
            self._condition_row("生成允许条件", f"指数:{indexes_freshness}｜行业:{industry_freshness}｜海外:{overseas_freshness}", generated.strftime("%Y-%m-%d %H:%M"), "单项数据缺失不阻止生成，但必须在正文降级说明"),
        ]
        return "\n".join([
            "## 分析前提",
            "",
            "| 分析条件 | 当前状态 | 数据日期/截止时间 | 对结论的影响 |",
            "|---|---|---|---|",
            *rows,
            "",
        ])

    @staticmethod
    def _clean_markdown(text: str) -> str:
        cleaned = text.strip()
        if cleaned.startswith("```") and cleaned.endswith("```"):
            lines = cleaned.splitlines()
            cleaned = "\n".join(lines[1:-1]).strip()
        if not cleaned:
            raise LLMError("模型返回了空报告")
        return cleaned

    @staticmethod
    def _model_safe_payload(value: Any, *, list_limit: int = 80, text_limit: int = 3000) -> Any:
        """Remove raw transport payloads before sending data to an LLM.

        Raw Eastmoney batch responses are still preserved in the sealed snapshot
        and cache files for auditability.  The model only needs normalized
        research fields; sending raw tables can explode context length.
        """
        raw_keys = {
            "raw",
            "raw_batch",
            "raw_batches",
            "rawTable",
            "raw_payload",
            "raw_payload_path",
            "response_text",
        }
        if isinstance(value, dict):
            cleaned = {}
            for key, item in value.items():
                if str(key) in raw_keys:
                    continue
                cleaned[key] = ReportGenerationService._model_safe_payload(
                    item, list_limit=list_limit, text_limit=text_limit
                )
            return cleaned
        if isinstance(value, list):
            trimmed = value[:list_limit]
            result = [
                ReportGenerationService._model_safe_payload(item, list_limit=list_limit, text_limit=text_limit)
                for item in trimmed
            ]
            if len(value) > list_limit:
                result.append({"_truncated": f"仅保留前 {list_limit} 条，共 {len(value)} 条"})
            return result
        if isinstance(value, str) and len(value) > text_limit:
            return value[:text_limit] + f"…【已截断，原始长度 {len(value)} 字符】"
        return value

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(text, encoding="utf-8")
        temp.replace(path)

    def _unique_paths(self, now: datetime) -> tuple[Path, Path]:
        folder = self.root / "reports" / "daily"
        folder.mkdir(parents=True, exist_ok=True)
        base = now.strftime("%Y-%m-%d_%H-%M-%S_premarket")
        markdown = folder / f"{base}.md"
        suffix = 2
        while markdown.exists() or markdown.with_suffix(".json").exists():
            markdown = folder / f"{base}_{suffix}.md"
            suffix += 1
        return markdown, markdown.with_suffix(".json")

    @staticmethod
    def _premarket_inputs_from_snapshot(snapshot: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        items = snapshot_items_by_key(snapshot)

        def payload(key: str) -> dict[str, Any]:
            item = items.get(key) or {}
            value = item.get("normalized_payload")
            result = dict(value) if isinstance(value, dict) else {}
            result["_freshness_status"] = "current" if item.get("status") == "loaded" else "missing"
            result["_freshness_label"] = "本次新采集" if item.get("status") == "loaded" else "本次采集缺失/降级"
            if item.get("error_message"):
                result["_freshness_note"] = str(item["error_message"])
            return result

        return (
            payload("premarket.indexes"),
            payload("premarket.industry_rotation"),
            payload("premarket.overseas"),
            payload("premarket.geopolitics"),
        )

    def generate_from_snapshot(
        self,
        profile_id: str,
        snapshot: dict[str, Any],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        return self.generate(profile_id, now=now, _sealed_snapshot=snapshot)

    def generate(
        self,
        profile_id: str,
        now: datetime | None = None,
        _sealed_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("报告模型配置不存在或未启用")

        generated = self._now(now)
        if _sealed_snapshot:
            indexes, industry, overseas, geopolitics = self._premarket_inputs_from_snapshot(_sealed_snapshot)
            indexes_path = industry_path = overseas_path = None
            other_cached = {
                "macro": {"status": "数据缺失"},
                "news": {"status": "数据缺失"},
                "geopolitics": geopolitics,
            }
        else:
            processed = self.root / "data_cache" / "processed"
            industry, industry_path = self._market_json(processed, "eastmoney_industry_rotation_*.json", "industry", "行业", generated)
            indexes, indexes_path = self._market_json(processed, "eastmoney_indexes_*.json", "indexes", "六大指数", generated)
            overseas, overseas_path = self._market_json(processed, "eastmoney_overseas_*.json", "overseas", "海外", generated)
            other_cached = self._optional_research_cache(now=generated)
            geopolitics = other_cached.get("geopolitics") or {"status": "数据缺失"}
        coverage = float(industry.get("coverage") or 0)
        coverage_status = "完整覆盖" if coverage >= 0.90 else "部分覆盖"
        overseas_coverage = float(overseas.get("coverage") or 0)
        latest_context = self.db.latest_context(report_limit=0, idea_limit=30)
        mode = self._report_mode(generated, overseas.get("_freshness_status") == "current")
        premise_table = self._analysis_premise_table(generated, mode, indexes, industry, overseas, geopolitics, len(latest_context.get("ideas") or []))
        api_key = None if is_keyless_profile(profile) else self.secrets.get(profile_id)
        if not api_key and not is_keyless_profile(profile) and not getattr(self.client, "supports_mock_fallback", False):
            raise ValueError("所选报告模型尚未保存 API Key")
        generated_at = generated.isoformat(timespec="seconds")
        title = f"A股盘前研究推演 - {generated.strftime('%Y-%m-%d %H:%M')}"

        context = ((self.root / "config" / "research_prompt.md").read_text(encoding="utf-8")
                   if snapshot_context(_sealed_snapshot) else build_research_context(self.db, self.root))
        cache_context = {
            "analysis_premise": {"table": premise_table, **mode},
            "indexes": self._model_safe_payload(indexes),
            "industry": self._model_safe_payload(industry),
            "overseas": self._model_safe_payload(overseas),
            "other_cached_research": self._model_safe_payload(other_cached),
        }
        system = (
            f"{context}\n\n# 本次盘前推演缓存数据\n"
            f"{json.dumps(cache_context, ensure_ascii=False)}\n\n"
            "# 强制输出规则\n"
            "输出完整 Markdown 盘前研究报告。第一段必须保留并呼应系统提供的分析前提表。"
            "六大A股指数若为当前窗口已更新，必须用于市场状态判断；若缺失或非当前窗口，必须明确降级，不得编造成最新数据。"
            "行业数据若为当前窗口已更新，必须完整引用但可压缩表述；若缺失或非当前窗口，必须明确降级，不得称完整排名。"
            "用户观点只能作为待验证假设。"
            "任何缺失的海外、宏观、消息或国际政治数据必须写明‘数据缺失’，不得补写成已发生事实。"
            f"当前行业覆盖率为 {coverage:.1%}（{coverage_status}）；覆盖不足时仍可推演，但不得把结果描述为全市场完整排名。"
            "必须包含今日结论、海外映射、国际政治与政策、宏观、市场状态、55行业轮换、重点行业、龙头候选、风险、数据质量。"
        )
        research_context = snapshot_context(_sealed_snapshot)
        system = EVIDENCE_RULES + "\n" + system + "\n" + context_prompt(research_context)
        body, usage = self.client.complete(
            profile,
            api_key,
            [{"role": "system", "content": system}, {"role": "user", "content": f"生成 {generated.strftime('%Y-%m-%d %H:%M')} 的A股盘前推演。"}],
            module_name="premarket_report",
            prompt_version="inline-1.0.0",
            input_summary=f"{generated.date().isoformat()} 行业覆盖率 {coverage:.1%} 海外覆盖率 {overseas_coverage:.1%}",
            response_format="markdown",
        )
        body = self._clean_markdown(body)
        body, question_rows = append_question_check(body, research_context)
        source_table = snapshot_provenance_table(_sealed_snapshot) if _sealed_snapshot else ""
        markdown_text = (
            f"# {title}\n\n"
            "> 本报告仅用于研究辅助，不构成投资建议或交易指令；人是最终决策者。\n\n"
            f"> 生成时间：{generated.strftime('%Y-%m-%d %H:%M')}（北京时间）｜行业覆盖率：{coverage:.1%}（{coverage_status}）｜海外覆盖率：{overseas_coverage:.1%}\n\n"
            f"{source_table}\n\n"
            f"{premise_table}\n"
            f"{body}\n"
        )
        metadata = {
            "research_session_id": research_context.get("id"),
            "question_coverage": question_rows,
            "date": generated.date().isoformat(),
            "frequency": "daily",
            "generated_at": generated_at,
            "data_as_of": industry.get("data_as_of") or industry.get("date"),
            "cutoff_at": mode["cutoff_at"],
            "report_mode": mode["report_mode"],
            "report_for_date": mode["report_for_date"],
            "post_open_data_used": mode["post_open_data_used"],
            "provider": f"{profile['name']} · {profile['model']}",
            "profile_id": profile_id,
            "model": profile["model"],
            "analysis_mode": "mock" if usage.get("mode") == "mock" else "model-assisted",
            "industry_coverage": coverage,
            "industry_coverage_status": coverage_status,
            "overseas_coverage": overseas_coverage,
            "indexes_coverage": indexes.get("coverage"),
            "indexes_freshness": indexes.get("_freshness_status"),
            "industry_freshness": industry.get("_freshness_status"),
            "overseas_freshness": overseas.get("_freshness_status"),
            "indexes_cache": str(indexes_path) if indexes_path else None,
            "industry_cache": str(industry_path) if industry_path else None,
            "overseas_cache": str(overseas_path) if overseas_path else None,
            "usage": usage,
            "snapshot_id": _sealed_snapshot.get("id") if _sealed_snapshot else None,
        }
        markdown_path, json_path = self._unique_paths(generated)
        try:
            self._atomic_write(markdown_path, markdown_text)
            self._atomic_write(json_path, json.dumps(metadata, ensure_ascii=False, indent=2))
            self.db.sync_reports(self.root)
            report = self.db.get_report_by_path(markdown_path)
            if not report:
                raise RuntimeError("报告文件已生成，但未能导入历史数据库")
            self.db.set_setting("report_profile_id", profile_id)
            return report
        except Exception:
            markdown_path.unlink(missing_ok=True)
            json_path.unlink(missing_ok=True)
            raise

    def delete(self, report_id: int, now: datetime | None = None) -> dict[str, Any]:
        report = self.db.get_report(report_id)
        if not report:
            raise ValueError("报告不存在")
        reports_root = (self.root / "reports").resolve()
        configured = [report.get("markdown_path"), report.get("json_path")]
        paths = [Path(value).resolve() for value in configured if value]
        for path in paths:
            if reports_root not in path.parents:
                raise ValueError("报告文件不在项目 reports 目录，拒绝删除")

        deleted_at = self._now(now)
        trash = reports_root / ".trash" / f"{deleted_at.strftime('%Y-%m-%d_%H-%M-%S')}_{report_id}"
        suffix = 2
        while trash.exists():
            trash = reports_root / ".trash" / f"{deleted_at.strftime('%Y-%m-%d_%H-%M-%S')}_{report_id}_{suffix}"
            suffix += 1
        trash.mkdir(parents=True)
        moved: list[tuple[Path, Path]] = []
        try:
            for source in paths:
                if not source.exists():
                    continue
                destination = trash / source.name
                source.replace(destination)
                moved.append((source, destination))
            if not self.db.delete_report_record(report_id):
                raise ValueError("报告不存在")
        except Exception:
            for source, destination in reversed(moved):
                if destination.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    destination.replace(source)
            if trash.exists() and not any(trash.iterdir()):
                trash.rmdir()
            raise
        return {"deleted": True, "report_id": report_id, "trash_path": str(trash)}
