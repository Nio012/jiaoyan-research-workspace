from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from advisor.analysis.eastmoney_rotation import load_mapping, parse_industry_tables, score_observation
from advisor.connectors.eastmoney_connector import EastmoneyConnector
from advisor.connectors.free_market_data import (
    fetch_free_55_industry_rotation,
    fetch_free_a_share_indexes,
    fetch_free_geopolitical_news,
    fetch_free_overseas_mapping,
    is_valid_eastmoney_api_response,
)
from advisor.web.data_freshness import (
    SHANGHAI,
    batch_fetched_at,
    batch_file_is_current,
    batch_file_reusable,
    normalize_refresh_mode,
    shanghai_now,
    window_start,
)
from advisor.web.db import ResearchDatabase, utc_now


A_SHARE_INDEXES = {
    "上证指数": ("000001", "1.000001"),
    "沪深300": ("000300", "1.000300"),
    "中证500": ("000905", "1.000905"),
    "中证1000": ("000852", "1.000852"),
    "创业板指": ("399006", "0.399006"),
    "科创50": ("000688", "1.000688"),
}


def _float_or_none(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").strip()
    if text.endswith("%"):
        text = text[:-1]
    import re
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group(0)) if match else None


def _latest_table_value(item: dict[str, Any], labels: tuple[str, ...], hints: tuple[str, ...] = ()) -> Any:
    name_map = {str(key): str(value) for key, value in (item.get("nameMap") or {}).items()}
    fields = [field for field, label in name_map.items() if any(label_name == label or label_name in label for label_name in labels)]
    fields.extend(field for field in hints if field not in fields)
    for table_name in ("rawTable", "table"):
        table = item.get(table_name) or {}
        for field in fields:
            value = table.get(field)
            if isinstance(value, list) and value:
                return value[0]
            if value not in (None, ""):
                return value
    return None


def _latest_table_date(item: dict[str, Any]) -> str | None:
    for table_name in ("table", "rawTable"):
        head = (item.get(table_name) or {}).get("headName")
        if isinstance(head, list) and head:
            return str(head[0]).replace("(日)", "").strip()
        if head:
            return str(head).replace("(日)", "").strip()
    return None


class DataJobManager:
    def __init__(self, project_root: Path, db: ResearchDatabase, secrets):
        self.root, self.db, self.secrets = project_root, db, secrets
        self._threads: dict[str, threading.Thread] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self.recover_stale_jobs()

    def recover_stale_jobs(self) -> int:
        """Mark any leftover non-terminal jobs from a previous crashed process as aborted."""
        if self.db is None:
            return 0
        recovered = 0
        with self._lock:
            for job in self.db.list_jobs(50):
                if job.get("status") in {"queued", "running", "cancelling"} and job["id"] not in self._threads:
                    self.db.update_job(
                        job["id"],
                        status="aborted",
                        message="服务重启前任务未完成，已自动清理恢复",
                        finished_at=utc_now(),
                    )
                    recovered += 1
            for job_id, thread in list(self._threads.items()):
                if not thread.is_alive():
                    self._threads.pop(job_id, None)
                    self._cancel.pop(job_id, None)
        return recovered

    def start(self, job_type: str, force: bool = False, refresh_mode: str | None = None) -> dict[str, Any]:
        if job_type not in {"indexes", "industry", "overseas", "geopolitics", "premarket"}:
            raise ValueError("任务类型仅支持 indexes、industry、overseas、geopolitics 或 premarket")
        api_key = self.secrets.get_data_source("eastmoney") or ""
        mode = normalize_refresh_mode(refresh_mode, force=force)
        with self._lock:
            for job_id, thread in list(self._threads.items()):
                if not thread.is_alive():
                    self._threads.pop(job_id, None)
                    self._cancel.pop(job_id, None)
            active = [job for job in self.db.list_jobs(20) if job["status"] in {"queued", "running", "cancelling"}]
            if active:
                raise ValueError("已有数据任务在运行")
            total = self._total_batches(job_type)
            job = self.db.create_job(job_type, total)
            event = threading.Event(); self._cancel[job["id"]] = event
            thread = threading.Thread(target=self._run, args=(job["id"], job_type, api_key, mode == "force_all", event, mode), daemon=True, name=f"eastmoney-{job_type}")
            self._threads[job["id"]] = thread; thread.start()
        return job

    def _run_free_fallback(self, job_type: str, run_at: datetime) -> tuple[int, list[str]]:
        """Populate processed files via zero-quota multi-channel endpoints (honestly counts each succeeded target)."""
        proc = self.root / "data_cache" / "processed"
        proc.mkdir(parents=True, exist_ok=True)
        today_str = run_at.date().isoformat()
        completed = 0
        errors: list[str] = []
        targets = ["indexes", "industry", "overseas", "geopolitics"] if job_type == "premarket" else [job_type]
        if "indexes" in targets:
            idx = fetch_free_a_share_indexes(now=run_at)
            if idx.get("indexes"):
                self._write_atomic(proc / f"eastmoney_indexes_{today_str}.json", idx)
                completed += 1
            else:
                errors.append("零积分 A 股六大指数未获取到数据")
        if "industry" in targets:
            ind = fetch_free_55_industry_rotation(self.root, now=run_at)
            if ind.get("ranking"):
                self._write_atomic(proc / f"eastmoney_industry_rotation_{today_str}.json", ind)
                completed += 11
            else:
                errors.append("零积分 55 行业轮换未获取到数据")
        if "overseas" in targets:
            ovs = fetch_free_overseas_mapping(now=run_at)
            if ovs.get("items"):
                self._write_atomic(proc / f"eastmoney_overseas_{today_str}.json", ovs)
                completed += 6
            else:
                errors.append("零积分海外映射未获取到数据")
        if "geopolitics" in targets:
            geo = fetch_free_geopolitical_news(now=run_at)
            if geo.get("items"):
                self._write_atomic(proc / f"geopolitical_events_{today_str}.json", geo)
                completed += 1
            else:
                errors.append("零积分国际要闻未获取到数据")
        return completed, errors

    @staticmethod
    def _total_batches(job_type: str) -> int:
        return {"indexes": 1, "industry": 11, "overseas": 6, "geopolitics": 1, "premarket": 19}[job_type]

    def cancel(self, job_id: str) -> dict[str, Any]:
        event = self._cancel.get(job_id)
        if not event:
            raise ValueError("任务不存在或已结束")
        event.set()
        return self.db.update_job(job_id, status="cancelling", message="将在当前批次结束后停止")

    def _run(self, job_id: str, job_type: str, api_key: str, force: bool, cancel: threading.Event, refresh_mode: str = "smart") -> None:
        if job_type == "premarket":
            self._run_premarket(job_id, api_key, force, cancel, refresh_mode=refresh_mode)
            return
        total = self._total_batches(job_type)
        errors: list[dict[str, Any]] = []
        completed = 0
        reused = 0
        fetched = 0
        run_at = datetime.now(SHANGHAI)
        mode = normalize_refresh_mode(refresh_mode, force=force)
        self.db.update_job(job_id, status="running", message="任务已启动")
        try:
            if not api_key and job_type in {"indexes", "industry", "overseas", "geopolitics"}:
                self.db.update_job(job_id, message="未配置东财妙想 Key，自动启用零积分多通道更新…")
                done, fb_errors = self._run_free_fallback(job_type, run_at)
                status = "completed" if not fb_errors else "completed_with_errors"
                self.db.update_job(
                    job_id,
                    status=status,
                    completed_batches=min(done, total),
                    message=f"零积分多通道完成 {min(done, total)}/{total} 批",
                    errors_json=json.dumps([{"batch": 0, "error": e} for e in fb_errors], ensure_ascii=False),
                    finished_at=utc_now(),
                )
                return
            connector = EastmoneyConnector(api_key=api_key, timeout=30)
            switched_free = False
            for batch in range(total):
                if cancel.is_set():
                    self.db.update_job(job_id, status="cancelled", completed_batches=completed, message="用户停止", errors_json=json.dumps(errors, ensure_ascii=False), finished_at=utc_now())
                    return
                self.db.update_job(job_id, current_batch=batch + 1, completed_batches=completed, message=f"正在处理第 {batch + 1}/{total} 批")
                try:
                    output = self._batch_path(job_type, batch)
                    if output.exists() and not force and self._can_reuse_batch(job_type, output, now=run_at, refresh_mode=mode):
                        completed += 1
                        reused += 1
                        continue
                    payload = self._fetch_batch(connector, job_type, batch)
                    if job_type != "indexes" and not is_valid_eastmoney_api_response(payload.get("response")):
                        self.db.update_job(job_id, message="东财妙想积分耗尽或返回异常，已自动切换零积分多通道更新…")
                        done, fb_errors = self._run_free_fallback(job_type, run_at)
                        completed = min(done, total)
                        for e in fb_errors:
                            errors.append({"batch": batch + 1, "error": e})
                        switched_free = True
                        break
                    self._write_atomic(output, payload)
                    completed += 1
                    fetched += 1
                except Exception as exc:
                    errors.append({"batch": batch + 1, "error": str(exc)[:500]})
                self.db.update_job(job_id, completed_batches=completed, errors_json=json.dumps(errors, ensure_ascii=False))
                if batch < total - 1:
                    time.sleep(1.0)
            if not switched_free:
                min_ts = run_at if mode == "force_all" else None
                if job_type == "industry":
                    self._aggregate_industry(now=run_at, refresh_mode=mode, min_fetched_at=min_ts)
                elif job_type == "overseas":
                    self._aggregate_overseas(now=run_at, refresh_mode=mode, min_fetched_at=min_ts)
                elif job_type == "indexes":
                    self._aggregate_indexes(now=run_at, refresh_mode=mode, min_fetched_at=min_ts)
                elif job_type == "geopolitics":
                    self._aggregate_geopolitics(now=run_at, refresh_mode=mode)
            status = "completed" if not errors else "completed_with_errors"
            msg = f"零积分多通道完成 {completed}/{total} 批" if switched_free else f"完成 {completed}/{total} 批（新拉 {fetched} · 复用 {reused}）"
            self.db.update_job(job_id, status=status, completed_batches=completed, message=msg, errors_json=json.dumps(errors, ensure_ascii=False), finished_at=utc_now())
        except Exception as exc:
            errors.append({"batch": 0, "error": str(exc)[:500]})
            self.db.update_job(job_id, status="failed", completed_batches=completed, message="任务失败", errors_json=json.dumps(errors, ensure_ascii=False), finished_at=utc_now())
        finally:
            self._cancel.pop(job_id, None); self._threads.pop(job_id, None)

    def _run_premarket(self, job_id: str, api_key: str, force: bool, cancel: threading.Event, refresh_mode: str = "smart") -> None:
        stages = [("indexes", 0), *[("industry", i) for i in range(11)], *[("overseas", i) for i in range(6)], ("geopolitics", 0)]
        errors: list[dict[str, Any]] = []
        completed = 0
        reused = 0
        fetched = 0
        run_at = datetime.now(SHANGHAI)
        mode = normalize_refresh_mode(refresh_mode, force=force)
        self.db.update_job(job_id, status="running", message="全市场数据分层更新已启动")
        try:
            if not api_key:
                self.db.update_job(job_id, message="未配置东财妙想 Key，自动启用零积分多通道更新全市场数据…")
                done, fb_errors = self._run_free_fallback("premarket", run_at)
                status = "completed" if not fb_errors else "completed_with_errors"
                self.db.update_job(
                    job_id,
                    status=status,
                    completed_batches=min(done, len(stages)),
                    message=f"零积分多通道更新完成 {min(done, len(stages))}/{len(stages)} 批",
                    errors_json=json.dumps([{"stage": "premarket", "batch": 0, "error": e} for e in fb_errors], ensure_ascii=False),
                    finished_at=utc_now(),
                )
                return
            connector = EastmoneyConnector(api_key=api_key, timeout=30)
            switched_free = False
            for job_type, batch in stages:
                if cancel.is_set():
                    self.db.update_job(job_id, status="cancelled", completed_batches=completed, message="用户停止", errors_json=json.dumps(errors, ensure_ascii=False), finished_at=utc_now())
                    return
                self.db.update_job(job_id, current_batch=completed + 1, completed_batches=completed, message=f"正在检查/更新 {job_type} 第 {batch + 1} 批")
                did_fetch = False
                try:
                    output = self._batch_path(job_type, batch)
                    if output.exists() and not force and self._can_reuse_batch(job_type, output, now=run_at, refresh_mode=mode):
                        completed += 1
                        reused += 1
                    else:
                        payload = self._fetch_batch(connector, job_type, batch)
                        resp_check = payload.get("response")
                        invalid_quota = (
                            (job_type == "indexes" and not (resp_check or {}).get("indexes"))
                            or (job_type != "indexes" and not is_valid_eastmoney_api_response(resp_check))
                        )
                        if invalid_quota:
                            self.db.update_job(job_id, message="东财妙想积分耗尽，已自动切换零积分多通道完成 55 行业/海外/国际要闻更新…")
                            done, fb_errors = self._run_free_fallback("premarket", run_at)
                            completed = min(done, len(stages))
                            for e in fb_errors:
                                errors.append({"stage": job_type, "batch": batch + 1, "error": e})
                            switched_free = True
                            break
                        self._write_atomic(output, payload)
                        completed += 1
                        fetched += 1
                        did_fetch = True
                except Exception as exc:
                    errors.append({"stage": job_type, "batch": batch + 1, "error": str(exc)[:500]})
                self.db.update_job(job_id, completed_batches=completed, errors_json=json.dumps(errors, ensure_ascii=False))
                if did_fetch and completed < len(stages):
                    time.sleep(1.0)
            if not switched_free:
                min_ts = run_at if mode == "force_all" else None
                self._aggregate_indexes(now=run_at, refresh_mode=mode, min_fetched_at=min_ts)
                self._aggregate_industry(now=run_at, refresh_mode=mode, min_fetched_at=min_ts)
                self._aggregate_overseas(now=run_at, refresh_mode=mode, min_fetched_at=min_ts)
                self._aggregate_geopolitics(now=run_at, refresh_mode=mode)
            status = "completed" if not errors else "completed_with_errors"
            msg = (
                f"零积分多通道更新完成 {completed}/{len(stages)} 批"
                if switched_free
                else f"更新完成 {completed}/{len(stages)} 批（新拉 {fetched} · 复用 {reused}）"
            )
            self.db.update_job(job_id, status=status, completed_batches=completed, message=msg, errors_json=json.dumps(errors, ensure_ascii=False), finished_at=utc_now())
        except Exception as exc:
            errors.append({"stage": "premarket", "batch": 0, "error": str(exc)[:500]})
            self.db.update_job(job_id, status="failed", completed_batches=completed, message="数据更新失败", errors_json=json.dumps(errors, ensure_ascii=False), finished_at=utc_now())
        finally:
            self._cancel.pop(job_id, None); self._threads.pop(job_id, None)

    def _batch_path(self, job_type: str, batch: int) -> Path:
        folders = {
            "indexes": "eastmoney_index_batches",
            "industry": "eastmoney_rotation_batches",
            "overseas": "eastmoney_overseas_batches",
            "geopolitics": "eastmoney_geopolitical_batches",
        }
        folder = folders[job_type]
        path = self.root / "data_cache" / "raw" / folder / f"batch_{batch:02d}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _can_reuse_batch(self, job_type: str, output: Path, now: datetime | None = None, refresh_mode: str | None = None) -> bool:
        if refresh_mode is None:
            return batch_file_is_current(output, job_type, now)
        reusable, _ = batch_file_reusable(output, job_type, now, refresh_mode=refresh_mode)
        return reusable

    @staticmethod
    def _index_items_from_finance_response(response: dict[str, Any]) -> list[dict[str, Any]]:
        tables = (((response.get("data") or {}).get("searchDataResultDTO") or {}).get("dataTableDTOList") or [])
        indexes: list[dict[str, Any]] = []
        for item in tables:
            entity = str(item.get("entityName") or item.get("code") or "")
            match = next(((name, code) for name, (code, _) in A_SHARE_INDEXES.items() if name in entity or code in entity), None)
            if not match:
                continue
            name, code = match
            close = _float_or_none(_latest_table_value(item, ("最新收盘价", "收盘价", "最新价", "现价"), ("f2",)))
            pct_change = _float_or_none(_latest_table_value(item, ("涨跌幅",), ("f3",)))
            amount = _float_or_none(_latest_table_value(item, ("成交额",), ("f6",)))
            change = _float_or_none(_latest_table_value(item, ("涨跌额", "涨跌"), ("f4",)))
            trade_date = _latest_table_date(item)
            indexes.append({
                "name": name,
                "code": code,
                "trade_date": trade_date,
                "close": close,
                "pct_change": pct_change,
                "change": change,
                "amount": amount,
                "source": "eastmoney_finance_data",
            })
        return indexes

    def _fetch_indexes_batch(self, connector: EastmoneyConnector) -> dict[str, Any]:
        responses: list[dict[str, Any]] = []
        indexes: list[dict[str, Any]] = []
        items = list(A_SHARE_INDEXES.items())
        for start in range(0, len(items), 3):
            group = items[start:start + 3]
            names = "、".join(name for name, _ in group)
            query = f"查询{names}最新收盘价、涨跌幅、成交额"
            response = connector.finance_data(query)
            responses.append({"query": query, "response": response})
            indexes.extend(self._index_items_from_finance_response(response))
        deduped: dict[str, dict[str, Any]] = {}
        for item in indexes:
            deduped[str(item["name"])] = item
        ordered = [deduped[name] for name in A_SHARE_INDEXES if name in deduped]
        return {"requested": list(A_SHARE_INDEXES), "response": {"indexes": ordered, "raw": responses}, "fetched_at": utc_now()}

    def _fetch_batch(self, connector: EastmoneyConnector, job_type: str, batch: int) -> dict[str, Any]:
        if job_type == "indexes":
            return self._fetch_indexes_batch(connector)
        if job_type == "industry":
            mapping = load_mapping(self.root / "config" / "eastmoney_industry_mapping.yaml")
            items = list(mapping.items())[batch * 5:(batch + 1) * 5]
            proxies = list(dict.fromkeys(proxy for _, proxy in items))
            query = f"查询{'、'.join(proxies)}板块最新涨跌幅、成交额、主力净流入"
            return {"requested": [name for name, _ in items], "mapping": dict(items), "query": query, "response": connector.finance_data(query), "fetched_at": utc_now()}
        groups = yaml.safe_load((self.root / "config" / "overseas_pool.yaml").read_text(encoding="utf-8"))["groups"]
        if job_type == "overseas":
            names = [name for group in groups.values() for name in group]
            requested = names[batch * 5:(batch + 1) * 5]
            query = f"查询{'、'.join(requested)}最新收盘价和涨跌幅"
            return {"requested": requested, "query": query, "response": connector.finance_data(query), "fetched_at": utc_now()}
        query = "检索最近72小时美伊谈判、霍尔木兹海峡、中东冲突、俄乌、关税、制裁、出口管制、能源和航运相关新闻"
        return {"requested": ["geopolitics_72h"], "query": query, "response": connector.search_news(query), "fetched_at": utc_now()}

    @staticmethod
    def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)

    @staticmethod
    def _batch_eligible_for_aggregate(
        path: Path,
        job_type: str,
        generated_for: datetime,
        *,
        refresh_mode: str | None = None,
        min_fetched_at: datetime | None = None,
    ) -> bool:
        """Preserve force_all semantics during aggregation instead of silently downgrading to smart."""
        if refresh_mode == "force_all":
            if not path.exists():
                return False
            fetched = batch_fetched_at(path)
            if fetched is None:
                return False
            if min_fetched_at is not None:
                return fetched.astimezone(SHANGHAI) >= min_fetched_at.astimezone(SHANGHAI)
            return batch_file_is_current(path, job_type, generated_for)
        if refresh_mode is not None:
            ok, _ = batch_file_reusable(path, job_type, generated_for, refresh_mode=refresh_mode)
            return ok
        return batch_file_is_current(path, job_type, generated_for)

    def _aggregate_industry(
        self,
        now: datetime | None = None,
        refresh_mode: str | None = None,
        *,
        min_fetched_at: datetime | None = None,
    ) -> None:
        generated_for = shanghai_now(now)
        source_window = window_start("industry", generated_for)
        mapping = load_mapping(self.root / "config" / "eastmoney_industry_mapping.yaml")
        found = {}
        fresh_batch_count = 0
        for path in sorted((self.root / "data_cache" / "raw" / "eastmoney_rotation_batches").glob("batch_*.json")):
            if not self._batch_eligible_for_aggregate(
                path, "industry", generated_for, refresh_mode=refresh_mode, min_fetched_at=min_fetched_at
            ):
                continue
            fresh_batch_count += 1
            payload = json.loads(path.read_text(encoding="utf-8"))
            for obs in parse_industry_tables(payload["response"]):
                found[obs.source_industry] = obs
        rows, missing = [], []
        for industry, proxy in mapping.items():
            obs = found.get(proxy)
            if not obs:
                missing.append({"industry": industry, "proxy_industry": proxy}); continue
            row = score_observation(obs); row.update({"industry": industry, "proxy_industry": proxy, "is_proxy": industry != proxy}); rows.append(row)
        rows.sort(key=lambda x: x["total_score"], reverse=True)
        for rank, row in enumerate(rows, 1):
            row["rank"] = rank
            row["conclusion"] = "超配观察" if row["total_score"] >= 70 else "重点观察" if row["total_score"] >= 58 else "中性" if row["total_score"] >= 45 else "低配/风险"
        output = self.root / "data_cache" / "processed" / f"eastmoney_industry_rotation_{generated_for.date().isoformat()}.json"
        if not rows and output.exists():
            try:
                existing = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
            if existing.get("ranking"):
                return
        result = {
            "date": generated_for.date().isoformat(),
            "data_as_of": next((x["dates"][0] for x in rows if x["dates"]), None),
            "formula_version": "rotation_v2_unified",
            "coverage": len(rows) / len(mapping),
            "ranking": rows,
            "missing": missing,
            "generated_at": utc_now(),
            "source_window_start": source_window.isoformat(timespec="seconds"),
            "fresh_batch_count": fresh_batch_count,
            "total_batches": 11,
        }
        output.parent.mkdir(parents=True, exist_ok=True); self._write_atomic(output, result)

    def _aggregate_indexes(
        self,
        now: datetime | None = None,
        refresh_mode: str | None = None,
        *,
        min_fetched_at: datetime | None = None,
    ) -> None:
        generated_for = shanghai_now(now)
        source_window = window_start("indexes", generated_for)
        path = self._batch_path("indexes", 0)
        indexes = []
        if path.exists():
            ok = self._batch_eligible_for_aggregate(
                path, "indexes", generated_for, refresh_mode=refresh_mode, min_fetched_at=min_fetched_at
            )
            if ok:
                payload = json.loads(path.read_text(encoding="utf-8"))
                indexes = ((payload.get("response") or {}).get("indexes") or [])
        output = self.root / "data_cache" / "processed" / f"eastmoney_indexes_{generated_for.date().isoformat()}.json"
        if not indexes and output.exists():
            try:
                existing = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
            if existing.get("indexes") and float(existing.get("coverage") or 0) > 0:
                return
        dates = [item.get("trade_date") for item in indexes if item.get("trade_date")]
        result = {
            "date": generated_for.date().isoformat(),
            "data_as_of": max(dates) if dates else None,
            "coverage": len(indexes) / len(A_SHARE_INDEXES),
            "indexes": indexes,
            "missing": [name for name in A_SHARE_INDEXES if name not in {item.get("name") for item in indexes}],
            "generated_at": utc_now(),
            "source_window_start": source_window.isoformat(timespec="seconds"),
            "fresh_batch_count": 1 if indexes else 0,
            "total_batches": 1,
        }
        output.parent.mkdir(parents=True, exist_ok=True); self._write_atomic(output, result)

    def _aggregate_overseas(
        self,
        now: datetime | None = None,
        refresh_mode: str | None = None,
        *,
        min_fetched_at: datetime | None = None,
    ) -> None:
        generated_for = shanghai_now(now)
        source_window = window_start("overseas", generated_for)
        items, requested_total = [], 0
        fresh_batch_count = 0
        for path in sorted((self.root / "data_cache" / "raw" / "eastmoney_overseas_batches").glob("batch_*.json")):
            if not self._batch_eligible_for_aggregate(
                path, "overseas", generated_for, refresh_mode=refresh_mode, min_fetched_at=min_fetched_at
            ):
                continue
            fresh_batch_count += 1
            payload = json.loads(path.read_text(encoding="utf-8")); requested_total += len(payload.get("requested") or [])
            tables = ((((payload.get("response") or {}).get("data") or {}).get("searchDataResultDTO") or {}).get("dataTableDTOList") or [])
            for table_item in tables:
                table, names = table_item.get("table") or {}, table_item.get("nameMap") or {}
                reverse = {str(value): str(key) for key, value in names.items()}
                changes = table.get(reverse.get("涨跌幅", ""), [])
                closes = table.get(reverse.get("收盘价", ""), [])
                items.append({"entity": table_item.get("entityName"), "dates": table.get("headName") or [], "changes": changes, "closes": closes})
        output = self.root / "data_cache" / "processed" / f"eastmoney_overseas_{generated_for.date().isoformat()}.json"
        if not items and output.exists():
            try:
                existing = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
            if existing.get("items"):
                return
        result = {
            "date": generated_for.date().isoformat(),
            "requested": requested_total,
            "returned": len(items),
            "coverage": len(items) / 26,
            "items": items,
            "generated_at": utc_now(),
            "source_window_start": source_window.isoformat(timespec="seconds"),
            "fresh_batch_count": fresh_batch_count,
            "total_batches": 6,
        }
        output.parent.mkdir(parents=True, exist_ok=True); self._write_atomic(output, result)

    def _aggregate_geopolitics(self, now: datetime | None = None, refresh_mode: str | None = None) -> None:
        generated_for = shanghai_now(now)
        source_window = window_start("geopolitics", generated_for)
        path = self._batch_path("geopolitics", 0)
        payload = {}
        if path.exists() and batch_file_is_current(path, "geopolitics", generated_for):
            payload = json.loads(path.read_text(encoding="utf-8"))
        result = {
            "date": generated_for.date().isoformat(),
            "cutoff_at": generated_for.replace(hour=9, minute=30, second=0, microsecond=0).isoformat(timespec="seconds"),
            "source_window_start": source_window.isoformat(timespec="seconds"),
            "fresh_batch_count": 1 if payload else 0,
            "total_batches": 1,
            "query": payload.get("query"),
            "raw_response": payload.get("response") if payload else {},
            "generated_at": utc_now(),
        }
        output = self.root / "data_cache" / "processed" / f"geopolitical_events_{generated_for.date().isoformat()}.json"
        output.parent.mkdir(parents=True, exist_ok=True); self._write_atomic(output, result)
