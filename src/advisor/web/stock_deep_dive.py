from __future__ import annotations

from advisor.web.research_sessions import snapshot_context, context_prompt, append_question_check
from advisor.web.research_evidence import EVIDENCE_RULES, verify_documents
from advisor.llm.agy_cli import is_keyless_profile

import base64
import binascii
import json
import re
import shutil
import subprocess
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from advisor.connectors.a_stock_data_connector import AStockDataConnector
from advisor.connectors.eastmoney_connector import EastmoneyConnector
from advisor.document_processing import write_financial_table_candidates
from advisor.llm import LLMClient
from advisor.web.db import ResearchDatabase
from advisor.web.fundamental_skill import FundamentalSkillRuntime, SkillBundle
from advisor.web.information_collection import snapshot_provenance_table


PROMPT_VERSION = "enterprise_fundamental_research-1.0"
CNINFO_READER_PROMPT_VERSION = "cninfo_chunk_reader-1.0"
CN_TZ = ZoneInfo("Asia/Shanghai")
CNINFO_READER_CHUNK_LIMIT = 24
GLM52_STOCK_MIN_OUTPUT_TOKENS = 50_000
GLM52_STOCK_API_OUTPUT_TOKEN_LIMIT = 128_000
GLM52_STOCK_MIN_TIMEOUT_SECONDS = 600


def normalize_stock_code(value: str) -> str:
    raw = str(value or "").strip().upper()
    hk_match = re.fullmatch(r"(?:HK)?(\d{1,5})(?:\.HK)?", raw)
    if hk_match and ("HK" in raw or len(hk_match.group(1)) <= 5):
        if "HK" in raw or len(hk_match.group(1)) == 5:
            return f"{hk_match.group(1).zfill(5)}.HK"
    match = re.search(r"(\d{6})(?:\.(SH|SZ|BJ))?", raw)
    if not match:
        raise ValueError("股票代码必须包含 6 位 A 股数字或港股代码（如 02509.HK）")
    digits, suffix = match.group(1), match.group(2)
    if suffix:
        return f"{digits}.{suffix}"
    if digits.startswith(("6", "688", "689", "900")):
        return f"{digits}.SH"
    if digits.startswith(("0", "2", "3")):
        return f"{digits}.SZ"
    if digits.startswith(("4", "8", "9")):
        return f"{digits}.BJ"
    raise ValueError(f"无法判断股票交易所：{digits}")


def _compact(value: Any, limit: int = 1200) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str) if not isinstance(value, str) else value
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _estimate_chars_from_context_tokens(profile: dict[str, Any], ratio: float = 0.55) -> int:
    raw = profile.get("context_tokens") or profile.get("max_input_tokens") or 64000
    try:
        context_tokens = int(raw)
    except (TypeError, ValueError):
        context_tokens = 64000
    return max(12000, min(180000, int(context_tokens * ratio)))


def _chunk_text(text: str, size: int, overlap: int = 600) -> list[str]:
    text = str(text or "")
    if len(text) <= size:
        return [text] if text else []
    chunks = []
    start = 0
    step = max(1, size - max(0, overlap))
    while start < len(text):
        chunks.append(text[start : start + size])
        start += step
    return chunks


def _safe_filename(value: str, default: str = "uploaded_document") -> str:
    name = Path(str(value or default)).name
    name = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", name).strip("._")
    return name or default


def _cninfo_timestamp_value(value: str) -> int:
    text = str(value or "")
    match = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})(?:[_-]?(\d{2})(\d{2})(\d{2}))?", text)
    if not match:
        return 0
    year, month, day, hour, minute, second = match.groups()
    return int(f"{year}{month}{day}{hour or '00'}{minute or '00'}{second or '00'}")


def _cninfo_original_candidates(folder: Path, text_file: Path) -> list[Path]:
    candidates = [
        *list((folder / "_uploads").glob(f"{text_file.stem}.*")),
        *list((folder / "_downloads").glob(f"{text_file.stem}.*")),
    ]
    return [item for item in candidates if item.is_file()]


def _cninfo_source_origin(original_candidates: list[Path]) -> str:
    if any(path.parent.name == "_uploads" for path in original_candidates):
        return "upload"
    if any(path.parent.name == "_downloads" for path in original_candidates):
        return "download"
    return "cache"


def _cninfo_document_sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
    origin_rank = {"upload": 0, "download": 1, "cache": 2}.get(str(item.get("source_origin") or ""), 3)
    return (origin_rank, -int(item.get("sort_timestamp") or 0), str(item.get("file") or ""))


def _extract_docx_text(path: Path) -> str:
    paragraphs: list[str] = []
    namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        xml_members = ["word/document.xml"]
        xml_members.extend(sorted(name for name in names if re.fullmatch(r"word/(header|footer)\d+\.xml", name)))
        for member in xml_members:
            if member not in names:
                continue
            root = ET.fromstring(archive.read(member))
            for paragraph in root.findall(".//w:p", namespace):
                parts: list[str] = []
                for node in paragraph.iter():
                    tag = str(node.tag).rsplit("}", 1)[-1]
                    if tag == "t" and node.text:
                        parts.append(node.text)
                    elif tag == "tab":
                        parts.append("\t")
                line = "".join(parts).strip()
                if line:
                    paragraphs.append(line)
    return "\n".join(paragraphs)


def _extract_doc_text(path: Path) -> tuple[str, str | None]:
    textutil = shutil.which("textutil")
    if not textutil:
        return "", "本机未安装 textutil，Word .doc 已保存但未提取文本"
    result = subprocess.run(
        [textutil, "-convert", "txt", "-stdout", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        return result.stdout or "", (result.stderr or "Word .doc 文本提取失败").strip()[:300]
    return result.stdout or "", None


def _first_metric(payload: Any, names: tuple[str, ...]) -> Any:
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_text = str(key).strip()
            if any(name == key_text or name in key_text for name in names):
                return value
        for value in payload.values():
            found = _first_metric(value, names)
            if found not in (None, ""):
                return found
    if isinstance(payload, list):
        for item in payload:
            found = _first_metric(item, names)
            if found not in (None, ""):
                return found
    if isinstance(payload, str):
        for name in names:
            match = re.search(rf"{re.escape(name)}\s*[:：|]?\s*(-?\d+(?:\.\d+)?%?)", payload)
            if match:
                return match.group(1)
    return None


def _float_or_none(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(match.group(0)) if match else None


def _iter_eastmoney_tables(payload: Any):
    if isinstance(payload, dict):
        if isinstance(payload.get("table"), dict) and isinstance(payload.get("nameMap"), dict):
            yield payload
        for value in payload.values():
            yield from _iter_eastmoney_tables(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _iter_eastmoney_tables(item)


def _table_value(payload: Any, names: tuple[str, ...], field_hints: tuple[str, ...] = ()) -> Any:
    for item in _iter_eastmoney_tables(payload):
        name_map = {str(key): str(value) for key, value in (item.get("nameMap") or {}).items()}
        fields = [field for field, label in name_map.items() if any(name == label or name in label for name in names)]
        fields.extend(field for field in field_hints if field not in fields)
        for table_name in ("rawTable", "table"):
            table = item.get(table_name) or {}
            for field in fields:
                values = table.get(field)
                if isinstance(values, list) and values:
                    return values[0]
                if values not in (None, ""):
                    return values
        if "日期" in names or "数据日期" in names or "交易日" in names:
            head = (item.get("table") or {}).get("headName") or (item.get("rawTable") or {}).get("headName")
            if isinstance(head, list) and head:
                return head[0]
    return None


def _normalize_quote(quote: dict[str, Any]) -> dict[str, Any]:
    raw = quote.get("raw") if isinstance(quote.get("raw"), (dict, list)) else quote
    mapping = {
        "latest_price": ("最新价", "现价", "收盘价"),
        "day_change_pct": ("涨跌幅", "涨幅", "跌幅"),
        "day_change": ("涨跌额", "涨跌"),
        "amount": ("成交额",),
        "volume": ("成交量",),
        "turnover_rate": ("换手率",),
        "market_cap": ("总市值",),
        "free_float_market_cap": ("流通市值",),
        "pe": ("市盈率", "PE"),
        "pb": ("市净率", "PB"),
        "trading_day": ("交易日", "数据日期", "日期"),
    }
    field_hints = {
        "latest_price": ("f2",),
        "day_change_pct": ("f3",),
        "day_change": ("f4",),
        "amount": ("f6",),
        "volume": ("f5",),
        "turnover_rate": ("f8",),
        "market_cap": ("f20",),
        "free_float_market_cap": ("f21",),
        "pe": ("f115",),
        "pb": ("f23",),
        "trading_day": ("headName",),
    }
    normalized = dict(quote)
    for field, names in mapping.items():
        if normalized.get(field) in (None, ""):
            value = _table_value(raw, names, field_hints.get(field, ())) or _first_metric(raw, names)
            normalized[field] = _float_or_none(value) if field not in {"trading_day"} else value
    normalized.setdefault("source", "eastmoney_api")
    normalized.setdefault("fetched_at", datetime.now(CN_TZ).isoformat(timespec="seconds"))
    return normalized


class StockDeepDiveService:
    def __init__(
        self,
        project_root: Path,
        db: ResearchDatabase,
        secrets,
        *,
        client: LLMClient | None = None,
        quote_connector: Any | None = None,
        stock_data_connector: Any | None = None,
        skill_runtime: FundamentalSkillRuntime | None = None,
    ):
        self.project_root = project_root
        self.db = db
        self.secrets = secrets
        self.client = client or LLMClient()
        self.quote_connector = quote_connector
        self.stock_data_connector = stock_data_connector or AStockDataConnector(
            cache_root=self.project_root / "data_cache" / "a_stock_data"
        )
        self.skill_runtime = skill_runtime or FundamentalSkillRuntime(
            self.project_root / "skills" / "enterprise-fundamental-research-skill"
        )

    def _connector(self) -> Any:
        if self.quote_connector is not None:
            return self.quote_connector
        api_key = self.secrets.get_data_source("eastmoney")
        if not api_key:
            raise ValueError("东方财富数据密钥尚未保存，无法生成包含当日涨跌的个股分析")
        self.quote_connector = EastmoneyConnector(api_key=api_key)
        return self.quote_connector

    def _update_run_stage(
        self,
        run_id: str,
        *,
        stage: str,
        total: int = 0,
        completed: int = 0,
    ) -> None:
        if not run_id:
            return
        self.db.update_research_run(
            run_id,
            stage=stage,
            progress_total=max(0, int(total)),
            progress_completed=max(0, int(completed)),
        )

    def _cninfo_cache(self, stock_code: str) -> dict[str, Any]:
        digits = stock_code.split(".")[0]
        folder = self.project_root / "data_cache" / "cninfo" / digits
        if not folder.exists():
            return {
                "status": "missing", "folder": str(folder), "text_file_count": 0,
                "files": [], "documents": [], "excerpts": [], "total_chars": 0,
            }
        txt_files = sorted(folder.glob("*.txt"))
        documents = []
        total_chars = 0
        for file in txt_files:
            text = file.read_text(encoding="utf-8", errors="ignore")
            table_result = write_financial_table_candidates(file, source_title=file.stem, source_file=file.name)
            original_candidates = _cninfo_original_candidates(folder, file)
            source_origin = _cninfo_source_origin(original_candidates)
            total_chars += len(text)
            item = {
                "file": file.name,
                "path": str(file),
                "original_path": str(original_candidates[0]) if original_candidates else "",
                "source_origin": source_origin,
                "sort_timestamp": _cninfo_timestamp_value(file.name),
                "char_count": len(text),
                "excerpt": _compact(text, 1800),
                "table_status": table_result.get("status"),
                "table_path": table_result.get("table_path"),
                "table_line_count": table_result.get("line_count", 0),
            }
            documents.append(item)
        documents = sorted(documents, key=_cninfo_document_sort_key)
        excerpts = [
            {"file": item["file"], "source_origin": item.get("source_origin"), "excerpt": item["excerpt"]}
            for item in documents[:8]
        ]
        return {
            "status": "loaded" if txt_files else "empty",
            "folder": str(folder),
            "text_file_count": len(txt_files),
            "files": [item["file"] for item in documents],
            "documents": documents,
            "excerpts": excerpts,
            "total_chars": total_chars,
        }

    def save_cninfo_upload(self, data: dict[str, Any]) -> dict[str, Any]:
        stock_code = normalize_stock_code(str(data.get("stock_code") or ""))
        digits = stock_code.split(".")[0]
        filename = _safe_filename(str(data.get("filename") or "uploaded_document.txt"))
        title = str(data.get("title") or Path(filename).stem).strip() or Path(filename).stem
        try:
            raw = base64.b64decode(str(data.get("content_base64") or ""), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("上传文件内容不是有效的 base64") from exc
        if not raw:
            raise ValueError("上传文件不能为空")
        if len(raw) > 30_000_000:
            raise ValueError("单个文件不能超过 30MB")

        folder = self.project_root / "data_cache" / "cninfo" / digits
        upload_folder = folder / "_uploads"
        upload_folder.mkdir(parents=True, exist_ok=True)
        stem = _safe_filename(f"{datetime.now(CN_TZ).strftime('%Y%m%d_%H%M%S')}_{Path(filename).stem}")
        suffix = Path(filename).suffix.lower() or ".txt"
        original_path = upload_folder / f"{stem}{suffix}"
        original_path.write_bytes(raw)

        warnings: list[str] = []
        text = ""
        if suffix == ".pdf":
            pdftotext = shutil.which("pdftotext")
            if pdftotext:
                result = subprocess.run(
                    [pdftotext, "-layout", str(original_path), "-"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                text = result.stdout or ""
                if result.returncode != 0:
                    warnings.append((result.stderr or "PDF 文本提取失败").strip()[:300])
            else:
                warnings.append("本机未安装 pdftotext，PDF 已保存但未提取文本")
        elif suffix == ".docx":
            try:
                text = _extract_docx_text(original_path)
            except (KeyError, ET.ParseError, zipfile.BadZipFile, OSError) as exc:
                warnings.append(f"Word .docx 文本提取失败：{exc}")
        elif suffix == ".doc":
            text, warning = _extract_doc_text(original_path)
            if warning:
                warnings.append(warning)
        else:
            for encoding in ("utf-8", "gb18030", "gbk"):
                try:
                    text = raw.decode(encoding)
                    break
                except UnicodeDecodeError:
                    continue
            if not text:
                text = raw.decode("utf-8", errors="ignore")
                warnings.append("文件编码无法可靠识别，已按 UTF-8 忽略错误解码")
        text = text.strip()
        text_path = folder / f"{stem}.txt"
        header = "\n".join([
            f"标题：{title}",
            f"股票：{stock_code}",
            f"原始文件：{original_path.name}",
            f"上传时间：{datetime.now(CN_TZ).isoformat(timespec='seconds')}",
            "",
        ])
        if text:
            text_path.write_text(header + text, encoding="utf-8")
        else:
            text_path.write_text(header + "【数据缺口】原始文件已保存，但未能提取可分析文本。", encoding="utf-8")
            warnings.append("未能提取可分析文本")
        table_result = write_financial_table_candidates(text_path, source_title=title, source_file=original_path.name)
        cache = self._cninfo_cache(stock_code)
        return {
            "saved": True,
            "stock_code": stock_code,
            "original_path": str(original_path),
            "text_path": str(text_path),
            "table_path": table_result.get("table_path"),
            "table_status": table_result.get("status"),
            "table_line_count": table_result.get("line_count", 0),
            "extracted_chars": len(text),
            "warnings": warnings,
            "cache": cache,
        }

    def _premise_table(
        self,
        *,
        cninfo: dict[str, Any],
        quote: dict[str, Any],
        stock_data: dict[str, Any],
        focus: str,
        now: datetime,
        bundle: SkillBundle,
    ) -> str:
        cninfo_status = f"已加载 {cninfo['text_file_count']} 份文本公告/财报" if cninfo.get("text_file_count") else "未发现本地文本缓存"
        quote_time = str(quote.get("fetched_at") or now.isoformat(timespec="seconds"))
        day_pct = quote.get("day_change_pct")
        day_pct_text = f"{day_pct:.2f}%" if isinstance(day_pct, (int, float)) else "未解析"
        focus_status = "已纳入" if focus.strip() else "未填写"
        stock_data_status = str(stock_data.get("status") or "missing")
        stock_data_gaps = len(stock_data.get("data_gaps") or [])
        quote_status = "已获取" if quote.get("status") != "missing" else f"获取失败：{quote.get('error') or '未说明原因'}"
        quote_effect = (
            "当日涨跌幅、成交额、换手率纳入技术与资金反馈判断"
            if quote.get("status") != "missing"
            else "行情数据缺失，相关结论降级且不得推测价格表现"
        )
        return "\n".join([
            "## 分析前提",
            "",
            "| 分析条件 | 当前状态 | 数据日期/截止时间 | 对结论的影响 |",
            "| --- | --- | --- | --- |",
            f"| 巨潮公告/财报缓存 | {cninfo_status} | {now.isoformat(timespec='minutes')} | 作为基本面与公告事实边界 |",
            f"| 东方财富行情 | {quote_status} | {quote_time} | {quote_effect} |",
            f"| a-stock-data 连接层 | {stock_data_status}，数据缺口 {stock_data_gaps} 项 | {stock_data.get('fetched_at') or now.isoformat(timespec='seconds')} | 财报、公司资料和公告在模型调用前由本地 Python 抓取 |",
            f"| 当日涨跌幅 | {day_pct_text} | {quote.get('trading_day') or quote_time} | 只代表时点资金反馈，不等同于收盘结论 |",
            f"| 用户关注点 | {focus_status} | {now.isoformat(timespec='minutes')} | 作为待验证假设，不直接当作事实 |",
            f"| 研究模式 | {bundle.research_mode} | {now.isoformat(timespec='minutes')} | 由企业基本面研究 Skill 编排模块和输出深度 |",
            f"| 行业范式 | {bundle.primary_framework or '行业证据不足'} | {now.isoformat(timespec='minutes')} | 辅助范式：{', '.join(bundle.auxiliary_frameworks) if bundle.auxiliary_frameworks else '无'} |",
            "| 外部调用边界 | 生成时由本地 Python 后端调用东方财富和所选模型 | 当前按钮触发时点 | Codex 实现阶段不主动抓取外部数据 |",
        ])

    def _quote_markdown(self, quote: dict[str, Any]) -> str:
        def fmt(key: str, suffix: str = "") -> str:
            value = quote.get(key)
            if isinstance(value, float):
                return f"{value:.2f}{suffix}"
            if isinstance(value, int):
                return f"{value}{suffix}"
            return f"{value}{suffix}" if value not in (None, "") else "未解析"

        return "\n".join([
            "## 东方财富时点行情",
            "",
            f"- 状态：{'已获取' if quote.get('status') != 'missing' else '获取失败'}",
            f"- 错误：{quote.get('error') or '无'}",
            f"- 获取时间：{quote.get('fetched_at') or '未标注'}",
            f"- 交易日：{quote.get('trading_day') or '未解析'}",
            f"- 最新价：{fmt('latest_price')}",
            f"- 当日涨跌幅：{fmt('day_change_pct', '%')}",
            f"- 当日涨跌额：{fmt('day_change')}",
            f"- 成交额：{fmt('amount')}",
            f"- 换手率：{fmt('turnover_rate', '%')}",
        ])

    def _stock_data_provenance_markdown(self, stock_data: dict[str, Any]) -> str:
        def cell(value: Any) -> str:
            return str(value if value not in (None, "") else "未标注").replace("|", "｜").replace("\n", " ")

        rows = [
            "## a-stock-data 数据来源与核验",
            "",
            "| 数据类型 | 原始数据源 | 状态 | 获取时间 | 数据截止日 | 是否经过二次计算 | 是否经过一级来源核验 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for section in ("market", "financial", "business", "announcements"):
            for item in (stock_data.get(section) or {}).values():
                if not isinstance(item, dict):
                    continue
                provenance = item.get("provenance") or {}
                rows.append(
                    "| "
                    + " | ".join([
                        cell(provenance.get("data_type")),
                        cell(provenance.get("original_source")),
                        cell(item.get("status")),
                        cell(provenance.get("fetched_at")),
                        cell(provenance.get("data_cutoff")),
                        cell(provenance.get("secondary_calculation")),
                        cell(provenance.get("primary_source_verified")),
                    ])
                    + " |"
                )
        gaps = stock_data.get("data_gaps") or []
        if gaps:
            rows.extend(("", f"> 数据缺口：{_compact(gaps, 2500)}"))
        return "\n".join(rows)

    def _cninfo_reading_markdown(self, cninfo_reading: dict[str, Any]) -> str:
        def cell(value: Any) -> str:
            return str(value if value not in (None, "") else "未标注").replace("|", "｜").replace("\n", " ")

        documents = cninfo_reading.get("documents") or []
        if not documents:
            return "## 巨潮本地文件读取清单\n\n未发现本次纳入模型的本地公告/财报文件。"
        rows = [
            "## 巨潮本地文件读取清单",
            "",
            f"- 读取模式：{cell(cninfo_reading.get('mode'))}",
            f"- 原文总字符：{cell(cninfo_reading.get('total_chars'))}；本次纳入字符：{cell(cninfo_reading.get('included_chars'))}",
            "",
            "| 文件 | 来源 | 原文字数 | 纳入字符 | 状态 |",
            "| --- | --- | ---: | ---: | --- |",
        ]
        for item in documents:
            rows.append(
                "| "
                + " | ".join([
                    cell(item.get("file")),
                    cell(item.get("source_origin")),
                    cell(item.get("char_count")),
                    cell(item.get("included_chars")),
                    cell(item.get("inclusion_status")),
                ])
                + " |"
            )
        return "\n".join(rows)

    def _build_messages(
        self,
        *,
        stock_code: str,
        stock_name: str,
        premise: str,
        cninfo_model_input: str,
        quote: dict[str, Any],
        stock_data: dict[str, Any],
        focus: str,
        bundle: SkillBundle,
        output_char_budget: int,
    ) -> list[dict[str, str]]:
        if output_char_budget > 0:
            output_budget_rule = (
                f"输出正文预算：{output_char_budget}字以内。这个预算只约束最终可见报告正文，"
                "不参与输入材料裁剪；API 输出 Token 上限仅用于防止接口提前截断，且包含 reasoning token。"
            )
        else:
            output_budget_rule = (
                "输出正文预算：不设显式正文上限。请以完整覆盖研究框架为准；"
                "API 输出 Token 上限仅用于防止接口提前截断，且包含 reasoning token。"
            )
        quant_anchors = (
            (stock_data.get("market") or {}).get("quant_anchors")
            if isinstance(stock_data.get("market"), dict)
            else None
        ) or stock_data.get("quant_anchors")
        peer_comp = (
            (stock_data.get("business") or {}).get("peer_comp")
            if isinstance(stock_data.get("business"), dict)
            else None
        ) or stock_data.get("peer_comp")

        sections = [
            "# 本次股票",
            f"- 股票：{stock_name}（{stock_code}）",
            f"- 用户关注点：{focus or '无'}",
            premise,
            cninfo_model_input,
            "# 东方财富个股时点行情快照",
            _compact(quote, 5000),
        ]
        if isinstance(quant_anchors, dict) and quant_anchors.get("available"):
            sections.extend([
                "# 60–120 日硬量化锚（无未来函数 3–5 年估值分位 × 90 日一致预期修正 × 120 日筹码/解禁排雷）",
                _compact(quant_anchors, 12000),
            ])
        if isinstance(peer_comp, dict) and peer_comp.get("peers"):
            sections.extend([
                "# 同赛道可比公司横向对比矩阵（Peer Comp）",
                _compact(peer_comp, 8000),
            ])
        sections.extend([
            "# a-stock-data 结构化公司与财务数据",
            _compact(stock_data, 40000),
            "# 输出要求",
            output_budget_rule,
            "严格执行已加载 Skill 和模块。明确区分事实、模型计算、市场预期、判断与数据缺口；面向 60–120 个交易日持股周期，必须优先引用无未来函数 PE-TTM/PB 分位、90 日一致预期上修/下修幅度、未来 120 日限售解禁与股东户数/融资趋势，并结合同赛道可比公司对比说明性价比；当日涨跌幅仅作时点资金反馈参考；每项结论给出验证和证伪指标；不得输出直接下单指令。",
        ])
        task = "\n\n".join(sections)
        return [
            {"role": "system", "content": bundle.content},
            {"role": "user", "content": task},
        ]

    def _cninfo_direct_pack(self, cninfo: dict[str, Any], *, budget_chars: int) -> tuple[str, dict[str, Any]]:
        documents = cninfo.get("documents") or []
        if not documents:
            return "# 巨潮本地公告/财报缓存摘要\n\n未发现本地年报/季报/公告正文缓存。", {
                "mode": "missing", "document_count": 0, "total_chars": 0, "included_chars": 0, "chunk_count": 0,
                "documents": [],
            }
        included = []
        used = 0
        document_meta = []
        table = [
            "| 文件 | 来源 | 原文字数 | 纳入方式 |",
            "| --- | --- | ---: | --- |",
        ]
        for doc in documents:
            path = Path(str(doc.get("path") or ""))
            text = path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""
            remaining = budget_chars - used
            if remaining <= 0:
                table.append(f"| {doc.get('file')} | {doc.get('source_origin') or 'cache'} | {doc.get('char_count', 0)} | 未纳入：超过本次上下文预算 |")
                document_meta.append({
                    "file": doc.get("file"),
                    "source_origin": doc.get("source_origin") or "cache",
                    "char_count": int(doc.get("char_count") or 0),
                    "included_chars": 0,
                    "inclusion_status": "excluded_budget",
                    "original_path": doc.get("original_path") or "",
                })
                continue
            piece = text[:remaining]
            used += len(piece)
            inclusion_status = "full" if len(piece) >= len(text) else "truncated"
            table.append(
                f"| {doc.get('file')} | {doc.get('source_origin') or 'cache'} | {len(text)} | "
                f"直接纳入 {len(piece)} 字{'（截断）' if inclusion_status == 'truncated' else ''} |"
            )
            document_meta.append({
                "file": doc.get("file"),
                "source_origin": doc.get("source_origin") or "cache",
                "char_count": len(text),
                "included_chars": len(piece),
                "inclusion_status": inclusion_status,
                "original_path": doc.get("original_path") or "",
            })
            included.append(f"## 文件：{doc.get('file')}\n\n{piece}")
        mode = "direct" if used >= int(cninfo.get("total_chars") or 0) else "direct_truncated"
        return "\n\n".join([
            "# 巨潮本地公告/财报缓存摘要",
            "以下为本次最终模型直接读取的一级来源文本。若显示未纳入或截断，相关结论必须降级。",
            "\n".join(table),
            self._cninfo_table_pack(cninfo, budget_chars=max(4000, int(budget_chars * 0.25))),
            *included,
        ]), {
            "mode": mode,
            "document_count": len(documents),
            "total_chars": int(cninfo.get("total_chars") or 0),
            "included_chars": used,
            "chunk_count": 0,
            "documents": document_meta,
        }

    def _cninfo_table_pack(self, cninfo: dict[str, Any], *, budget_chars: int) -> str:
        parts = []
        used = 0
        for doc in cninfo.get("documents") or []:
            table_path = Path(str(doc.get("table_path") or ""))
            if not table_path.is_file():
                continue
            text = table_path.read_text(encoding="utf-8", errors="ignore")
            remaining = budget_chars - used
            if remaining <= 0:
                break
            parts.append(text[:remaining])
            used += min(len(text), remaining)
        if not parts:
            return "# 财务表格候选抽取\n\n未抽取到可用财务表格候选。"
        return "\n\n".join([
            "# 财务表格候选抽取",
            "以下为从 PDF/TXT 版式文本中启发式抽取的财务表格候选行。它们用于提示模型重点核验，不等同于最终结构化财务数据。",
            *parts,
        ])

    def _cninfo_reader_digest(
        self,
        *,
        cninfo: dict[str, Any],
        stock_code: str,
        stock_name: str,
        focus: str,
        profile: dict[str, Any],
        api_key: str | None,
        budget_chars: int,
        document_mode: str,
        run_id: str = "",
    ) -> tuple[str, dict[str, Any]]:
        self._update_run_stage(run_id, stage="analyzing_rough", total=3, completed=0)
        direct_pack, direct_meta = self._cninfo_direct_pack(cninfo, budget_chars=budget_chars)
        pdf_notice = (
            "\n\n> PDF 原文直读状态：当前通用模型适配器尚未启用文件上传/原生 PDF 输入，已降级为原始 PDF 留痕 + TXT 抽取 + 财务表格候选。"
            if document_mode == "pdf_direct" else ""
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "你是企业基本面研究的信息粗读员。只依据给定一级来源文本和财务表格候选，"
                    "输出事实底稿，不要给投资建议，不要编造未给出的数据。"
                ),
            },
            {
                "role": "user",
                "content": "\n\n".join([
                    "请粗读以下巨潮一级来源材料包，并输出结构化事实底稿。",
                    f"股票：{stock_name}（{stock_code}）",
                    f"用户关注点：{focus or '无'}",
                    f"文档处理模式：{document_mode}",
                    direct_pack,
                ]) + pdf_notice,
            },
        ]
        summary, _usage = self.client.complete(
            profile,
            api_key,
            messages,
            module_name="stock_cninfo_reader",
            prompt_version=CNINFO_READER_PROMPT_VERSION,
            input_summary=f"{stock_name} cninfo reader digest",
            response_format="markdown",
        )
        self._update_run_stage(run_id, stage="analyzing_rough", total=3, completed=1)
        return "\n\n".join([
            "# 巨潮本地公告/财报粗读结果",
            "系统已先由粗读模型读取年报/季报/公告文本和财务表格候选，再把事实底稿交给精读模型。精读结论必须优先依据该底稿、财务表格候选和结构化数据。",
            pdf_notice.strip(),
            self._cninfo_table_pack(cninfo, budget_chars=max(6000, int(budget_chars * 0.3))),
            "## 粗读模型事实底稿",
            summary,
        ]), {
            "mode": "reader_digest",
            "document_count": len(cninfo.get("documents") or []),
            "total_chars": int(cninfo.get("total_chars") or 0),
            "included_chars": direct_meta.get("included_chars", 0),
            "chunk_count": 1,
            "documents": direct_meta.get("documents") or [],
            "document_mode": document_mode,
            "pdf_direct_status": "fallback_text_table" if document_mode == "pdf_direct" else "not_requested",
        }

    def _cninfo_chunk_reader(
        self,
        *,
        cninfo: dict[str, Any],
        stock_code: str,
        stock_name: str,
        focus: str,
        profile: dict[str, Any],
        api_key: str | None,
        budget_chars: int,
        document_mode: str = "auto",
        run_id: str = "",
    ) -> tuple[str, dict[str, Any]]:
        documents = cninfo.get("documents") or []
        chunk_size = max(8000, min(22000, int(budget_chars * 0.75)))
        chunk_tasks: list[tuple[dict[str, Any], int, int, str]] = []
        document_meta: list[dict[str, Any]] = []
        total_chunks = 0
        skipped_chunks = 0
        for doc in documents:
            path = Path(str(doc.get("path") or ""))
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            chunks = _chunk_text(text, chunk_size)
            stats = {
                "file": doc.get("file"),
                "source_origin": doc.get("source_origin") or "cache",
                "char_count": len(text),
                "included_chars": 0,
                "chunk_count": 0,
                "total_chunks": len(chunks),
                "skipped_chunks": 0,
                "inclusion_status": "excluded_budget",
                "original_path": doc.get("original_path") or "",
            }
            total_chunks += len(chunks)
            for index, chunk in enumerate(chunks, 1):
                if len(chunk_tasks) >= CNINFO_READER_CHUNK_LIMIT:
                    skipped_chunks += 1
                    stats["skipped_chunks"] += 1
                    continue
                chunk_tasks.append((doc, index, len(chunks), chunk))
                stats["included_chars"] += len(chunk)
                stats["chunk_count"] += 1
            if stats["chunk_count"] and stats["skipped_chunks"]:
                stats["inclusion_status"] = "partial"
            elif stats["chunk_count"]:
                stats["inclusion_status"] = "full"
            document_meta.append(stats)
        progress_total = max(3, len(chunk_tasks) + 2)
        self._update_run_stage(run_id, stage="analyzing_rough", total=progress_total, completed=0)
        summaries: list[str] = []
        chunk_count = 0
        for doc, index, doc_chunk_total, chunk in chunk_tasks:
            chunk_count += 1
            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是企业基本面研究的信息抽取员。只从给定巨潮一级来源文本中抽取事实，"
                        "不要写投资建议，不要补充外部知识。输出：关键财务事实、业务变化、客户/订单/产能、现金流、风险因素、待核验问题。"
                    ),
                },
                {
                    "role": "user",
                    "content": "\n\n".join([
                        "请研读以下巨潮一级来源文本分块，并输出结构化摘要。",
                        f"股票：{stock_name}（{stock_code}）",
                        f"用户关注点：{focus or '无'}",
                        f"文件：{doc.get('file')}｜分块：{index}/{doc_chunk_total}｜本块字符数：{len(chunk)}",
                        chunk,
                    ]),
                },
            ]
            summary, _usage = self.client.complete(
                profile,
                api_key,
                messages,
                module_name="stock_cninfo_reader",
                prompt_version=CNINFO_READER_PROMPT_VERSION,
                input_summary=f"{stock_name} {doc.get('file')} chunk {index}/{doc_chunk_total}",
                response_format="markdown",
            )
            summaries.append(f"## {doc.get('file')} · 分块 {index}/{doc_chunk_total}\n\n{summary}")
            self._update_run_stage(
                run_id,
                stage="analyzing_rough",
                total=progress_total,
                completed=chunk_count,
            )
        table = "\n".join([
            "| 指标 | 数值 |",
            "| --- | ---: |",
            f"| 文档数 | {len(documents)} |",
            f"| 原文总字符 | {int(cninfo.get('total_chars') or 0)} |",
            f"| 总分块数 | {total_chunks} |",
            f"| 已研读分块 | {chunk_count} |",
            f"| 因上限跳过分块 | {skipped_chunks} |",
        ])
        warning = (
            f"\n\n> 数据缺口：还有 {skipped_chunks} 个巨潮文本分块因本次上限未研读，涉及事项必须降级。"
            if skipped_chunks else ""
        )
        return "\n\n".join([
            "# 巨潮本地公告/财报分块阅读结果",
            "年报/季报原文较长，系统已先由所选模型逐块研读，再把分块摘要交给最终个股研究模型。最终结论必须优先依据这些一级来源摘要和结构化数据。",
            table + warning,
            (
                "> PDF 原文直读状态：当前通用模型适配器尚未启用文件上传/原生 PDF 输入，已降级为原始 PDF 留痕 + TXT 抽取 + 财务表格候选。"
                if document_mode == "pdf_direct" else ""
            ),
            self._cninfo_table_pack(cninfo, budget_chars=max(6000, int(budget_chars * 0.3))),
            *summaries,
        ]), {
            "mode": "chunked",
            "document_count": len(documents),
            "total_chars": int(cninfo.get("total_chars") or 0),
            "chunk_size": chunk_size,
            "chunk_count": chunk_count,
            "total_chunks": total_chunks,
            "skipped_chunks": skipped_chunks,
            "documents": document_meta,
            "document_mode": document_mode,
            "pdf_direct_status": "fallback_text_table" if document_mode == "pdf_direct" else "not_requested",
        }

    def _cninfo_model_input(
        self,
        *,
        cninfo: dict[str, Any],
        stock_code: str,
        stock_name: str,
        focus: str,
        profile: dict[str, Any],
        api_key: str | None,
        force_reader: bool = False,
        document_mode: str = "auto",
        run_id: str = "",
    ) -> tuple[str, dict[str, Any]]:
        budget_chars = _estimate_chars_from_context_tokens(profile)
        total_chars = int(cninfo.get("total_chars") or 0)
        if document_mode == "text_only":
            force_reader = False
        if force_reader and total_chars:
            reader_budget_chars = min(budget_chars, 18000)
            return self._cninfo_reader_digest(
                cninfo=cninfo,
                stock_code=stock_code,
                stock_name=stock_name,
                focus=focus,
                profile=profile,
                api_key=api_key,
                budget_chars=reader_budget_chars,
                document_mode=document_mode,
                run_id=run_id,
            )
        if total_chars <= budget_chars:
            return self._cninfo_direct_pack(cninfo, budget_chars=budget_chars)
        return self._cninfo_chunk_reader(
            cninfo=cninfo,
            stock_code=stock_code,
            stock_name=stock_name,
            focus=focus,
            profile=profile,
            api_key=api_key,
            budget_chars=budget_chars,
            document_mode=document_mode,
            run_id=run_id,
        )

    def _final_analysis_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        final_profile = dict(profile)
        model = str(final_profile.get("model") or "").lower()
        if "glm-5.2" in model:
            final_profile["context_tokens"] = max(
                int(final_profile.get("context_tokens") or 0),
                1_000_000,
            )
            final_profile["output_char_budget"] = int(final_profile.get("output_char_budget") or 50_000)
            final_profile["max_tokens"] = max(
                int(final_profile.get("max_tokens") or 0),
                GLM52_STOCK_API_OUTPUT_TOKEN_LIMIT,
            )
            final_profile["timeout"] = max(
                int(final_profile.get("timeout") or 0),
                GLM52_STOCK_MIN_TIMEOUT_SECONDS,
            )
        else:
            final_profile["output_char_budget"] = int(final_profile.get("output_char_budget") or 50_000)
        return final_profile

    @staticmethod
    def _truncation_warning(answer: str, usage: dict[str, Any], profile: dict[str, Any]) -> str:
        text = str(answer or "").strip()
        max_tokens = int(profile.get("max_tokens") or 0)
        completion_tokens = int((usage or {}).get("completion_tokens") or 0)
        details = (usage or {}).get("completion_tokens_details")
        reasoning_tokens = int(details.get("reasoning_tokens") or 0) if isinstance(details, dict) else 0
        hit_output_limit = bool(max_tokens and completion_tokens >= int(max_tokens * 0.98))
        dangling_markdown_table = bool(re.search(r"\n\|[-:| ]+\|\s*$", text))
        very_short_report = len(text) < 4000
        if dangling_markdown_table:
            return "模型输出停在 Markdown 表格分隔行，疑似被截断"
        if hit_output_limit and very_short_report:
            if reasoning_tokens:
                return f"模型输出达到 max_tokens={max_tokens}，其中 reasoning_tokens={reasoning_tokens}，可见正文过短"
            return f"模型输出达到 max_tokens={max_tokens}，可见正文过短"
        return ""

    def _archive_paths(self, *, stock_code: str, bundle: SkillBundle, now: datetime) -> dict[str, str]:
        stem = f"{now.strftime('%Y%m%d_%H%M%S_%f')}_{stock_code.split('.')[0]}_{bundle.research_mode}"
        outputs = self.skill_runtime.skill_root / "outputs"
        paths = {
            "archive_report_path": str(outputs / "reports" / f"{stem}.md"),
            "archive_source_log_path": str(outputs / "source_logs" / f"{stem}.json"),
        }
        if bundle.research_mode == "dcf":
            paths["archive_model_path"] = str(outputs / "models" / f"{stem}_dcf.md")
        return paths

    @staticmethod
    def _inputs_from_snapshot(snapshot: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if snapshot.get("status") != "sealed":
            raise ValueError("个股分析只能读取已封存的数据快照")
        payloads = {item["requirement_key"]: item for item in snapshot.get("items") or []}

        def section(key: str) -> dict[str, Any]:
            item = payloads.get(key) or {}
            payload = item.get("normalized_payload") or {}
            if not isinstance(payload, dict):
                return {}
            provenance = {
                "data_type": item.get("data_type"),
                "original_source": item.get("original_source"),
                "fetched_at": item.get("fetched_at"),
                "data_cutoff": item.get("data_cutoff"),
                "secondary_calculation": "是" if item.get("is_secondary_calculation") else "否",
                "primary_source_verified": item.get("primary_source_verified"),
            }
            result = {}
            for name, value in payload.items():
                if isinstance(value, dict):
                    enriched = dict(value)
                    enriched.setdefault("status", item.get("status"))
                    enriched.setdefault("provenance", provenance)
                    enriched.setdefault("error", item.get("error_message") or "")
                    result[name] = enriched
                else:
                    result[name] = {
                        "status": item.get("status"),
                        "data": value,
                        "provenance": provenance,
                        "error": item.get("error_message") or "",
                    }
            return result

        market = section("stock.market_and_valuation")
        financial = section("stock.financial_statements")
        business = section("stock.company_and_f10")
        announcements = section("stock.announcements")
        stock_data = {
            "status": "loaded" if not snapshot.get("data_gaps") else "partial",
            "snapshot_id": snapshot["id"],
            "fetched_at": snapshot.get("sealed_at") or snapshot.get("created_at"),
            "market": market,
            "financial": financial,
            "business": business,
            "announcements": announcements,
            "research_and_expectations": section("stock.research_and_expectations"),
            "market_signals": section("stock.market_signals"),
            "risk_and_capital": section("stock.risk_and_capital"),
            "data_gaps": snapshot.get("data_gaps") or [],
        }
        quote_item = market.get("quote") or next(iter(market.values()), {})
        quote_data = quote_item.get("data") if isinstance(quote_item, dict) else {}
        quote_data = quote_data if isinstance(quote_data, dict) else {}
        quote = {
            "status": quote_item.get("status") or "missing",
            "source": (quote_item.get("provenance") or {}).get("original_source") or "a_stock_data_snapshot",
            "fetched_at": (quote_item.get("provenance") or {}).get("fetched_at"),
            "trading_day": (quote_item.get("provenance") or {}).get("data_cutoff"),
            "latest_price": quote_data.get("latest_price", quote_data.get("price")),
            "day_change_pct": quote_data.get("day_change_pct", quote_data.get("change_pct")),
            "day_change": quote_data.get("day_change", quote_data.get("change_amt")),
            "amount": quote_data.get("amount", (quote_data.get("amount_wan") or 0) * 10000),
            "turnover_rate": quote_data.get("turnover_rate", quote_data.get("turnover_pct")),
            "raw": quote_data,
            "error": quote_item.get("error") or "",
        }
        return stock_data, quote

    def generate_from_snapshot(self, data: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
        return self.generate({**data, "_sealed_snapshot": snapshot})

    def generate(self, data: dict[str, Any]) -> dict[str, Any]:
        stock_code = normalize_stock_code(str(data.get("stock_code") or ""))
        stock_name = str(data.get("stock_name") or stock_code).strip() or stock_code
        profile_id = str(data.get("profile_id") or "")
        reader_profile_id = str(data.get("reader_profile_id") or profile_id)
        document_mode = str(data.get("document_mode") or "auto")
        focus = str(data.get("focus") or "").strip()
        requested_mode = "unified"
        run_id = str(data.get("_run_id") or "")
        now = data.get("now") if isinstance(data.get("now"), datetime) else datetime.now(CN_TZ)
        if now.tzinfo is None:
            now = now.replace(tzinfo=CN_TZ)

        profile = self.db.get_profile(profile_id)
        if not profile or not profile.get("enabled"):
            raise ValueError("模型配置不存在或未启用")
        api_key = None if is_keyless_profile(profile) else self.secrets.get(profile_id)
        if not api_key and not is_keyless_profile(profile) and not getattr(self.client, "supports_mock_fallback", False):
            raise ValueError("该模型尚未保存 API Key")
        reader_profile = self.db.get_profile(reader_profile_id) if reader_profile_id else profile
        if not reader_profile or not reader_profile.get("enabled"):
            raise ValueError("粗读模型配置不存在或未启用")
        reader_api_key = None if is_keyless_profile(reader_profile) else self.secrets.get(reader_profile["id"])
        if not reader_api_key and not is_keyless_profile(reader_profile) and not getattr(self.client, "supports_mock_fallback", False):
            raise ValueError("粗读模型尚未保存 API Key")

        sealed_snapshot = data.get("_sealed_snapshot") if isinstance(data.get("_sealed_snapshot"), dict) else None
        research_context = snapshot_context(sealed_snapshot)
        if sealed_snapshot:
            cninfo = snapshot_context(sealed_snapshot, "research.documents")
            if cninfo:
                verify_documents(cninfo)
            else:
                cninfo = {"status": "missing", "documents": [], "excerpts": [], "total_chars": 0}
            stock_data, quote = self._inputs_from_snapshot(sealed_snapshot)
        else:
            try:
                stock_data = self.stock_data_connector.fetch_stock_bundle(
                    stock_code,
                    stock_name,
                    requested_mode,
                )
            except Exception as exc:
                stock_data = {
                    "status": "missing", "stock_code": stock_code, "stock_name": stock_name,
                    "research_mode": requested_mode, "fetched_at": now.isoformat(timespec="seconds"),
                    "market": {}, "financial": {}, "business": {}, "announcements": {},
                    "data_gaps": [{"data_type": "a-stock-data 全量连接", "source": "a-stock-data", "status": "error", "error": str(exc)}],
                }
            cninfo = self._cninfo_cache(stock_code)
        evidence_text = "\n".join(
            [
                stock_name,
                focus,
                _compact(stock_data.get("business") or {}, 6000),
                _compact(stock_data.get("financial") or {}, 6000),
                _compact(stock_data.get("announcements") or {}, 4000),
                *[str(item.get("excerpt") or "") for item in cninfo.get("excerpts") or []],
            ]
        )
        market = "hk" if stock_code.endswith(".HK") else "a_share"
        bundle = self.skill_runtime.build_bundle(
            research_mode=requested_mode,
            stock_name=stock_name,
            evidence_text=evidence_text,
            focus=focus,
            market=market,
        )
        cninfo_model_input, cninfo_reading = self._cninfo_model_input(
            cninfo=cninfo,
            stock_code=stock_code,
            stock_name=stock_name,
            focus=focus,
            profile=reader_profile,
            api_key=reader_api_key,
            force_reader=str(reader_profile.get("id")) != profile_id or document_mode == "pdf_direct",
            document_mode=document_mode,
            run_id=run_id,
        )
        if not sealed_snapshot:
            try:
                quote = _normalize_quote(self._connector().stock_quote(stock_code, stock_name))
                quote.setdefault("status", "loaded")
            except Exception as exc:
                quote = {
                    "status": "missing", "source": "eastmoney_api", "stock_code": stock_code,
                    "stock_name": stock_name, "fetched_at": now.isoformat(timespec="seconds"), "error": str(exc),
                }
        premise = self._premise_table(
            cninfo=cninfo,
            quote=quote,
            stock_data=stock_data,
            focus=focus,
            now=now,
            bundle=bundle,
        )
        final_profile = self._final_analysis_profile(profile)
        messages = self._build_messages(
            stock_code=stock_code,
            stock_name=stock_name,
            premise=premise,
            cninfo_model_input=cninfo_model_input,
            quote=quote,
            stock_data=stock_data,
            focus=focus,
            bundle=bundle,
            output_char_budget=int(final_profile.get("output_char_budget") or 0),
        )
        messages[0]["content"] = EVIDENCE_RULES + "\n\n" + messages[0]["content"]
        messages[1]["content"] = context_prompt(research_context) + "\n\n" + messages[1]["content"]
        if run_id:
            current_run = self.db.get_research_run(run_id) or {}
            progress_total = max(3, int(current_run.get("progress_total") or 0))
            progress_completed = max(2, progress_total - 1)
            self._update_run_stage(
                run_id,
                stage="analyzing_final",
                total=progress_total,
                completed=progress_completed,
            )
        answer, usage = self.client.complete(
            final_profile,
            api_key,
            messages,
            module_name="stock_deep_dive",
            prompt_version=PROMPT_VERSION,
            input_summary=f"{stock_name} {stock_code} {focus}"[:500],
            response_format="markdown",
        )
        truncation_warning = self._truncation_warning(answer, usage, final_profile)
        if truncation_warning:
            raise ValueError(f"模型输出疑似截断：{truncation_warning}。请提高最大输出 Token，或换用更少思考 token 的模型后重新生成。")
        provenance_markdown = (
            snapshot_provenance_table(sealed_snapshot)
            if sealed_snapshot else self._stock_data_provenance_markdown(stock_data)
        )
        answer, coverage = append_question_check(answer, research_context)
        markdown = "\n\n".join([
            f"# {stock_name}（{stock_code}）企业基本面研究与估值",
            provenance_markdown,
            premise,
            self._cninfo_reading_markdown(cninfo_reading),
            self._quote_markdown(quote),
            answer,
        ])
        archive_paths = self._archive_paths(stock_code=stock_code, bundle=bundle, now=now)
        if sealed_snapshot:
            a_stock_sources = [{
                "type": "a_stock_data_snapshot",
                "requirement_key": item.get("requirement_key"),
                "data_type": item.get("data_type"),
                "original_source": item.get("original_source"),
                "fetched_at": item.get("fetched_at"),
                "data_cutoff": item.get("data_cutoff"),
                "status": item.get("status"),
                "is_secondary_calculation": item.get("is_secondary_calculation"),
                "primary_source_verified": item.get("primary_source_verified"),
                "error": item.get("error_message"),
            } for item in sealed_snapshot.get("items") or []]
        else:
            a_stock_sources = []
            for section in ("market", "financial", "business", "announcements"):
                for name, item in (stock_data.get(section) or {}).items():
                    provenance = item.get("provenance") if isinstance(item, dict) else {}
                    a_stock_sources.append({
                        "type": "a_stock_data",
                        "section": section,
                        "name": name,
                        "status": item.get("status") if isinstance(item, dict) else "missing",
                        "error": item.get("error") if isinstance(item, dict) else "字段结构异常",
                        **(provenance or {}),
                    })
        source_list = [
            {"type": "eastmoney_quote", "source": quote.get("source"), "status": quote.get("status"), "fetched_at": quote.get("fetched_at")},
            {
                "type": "cninfo_cache",
                "folder": cninfo.get("folder"),
                "text_file_count": cninfo.get("text_file_count"),
                "documents": cninfo_reading.get("documents") or [],
            },
            *a_stock_sources,
            {"type": "research_skill", "name": "enterprise-fundamental-research-skill", "version": PROMPT_VERSION, "loaded_files": list(bundle.loaded_files)},
        ]
        report_json = {
            "research_session_id": research_context.get("id"),
            "question_coverage": coverage,
            "evidence_documents": cninfo.get("documents", []),
            "usage": usage,
            "focus": focus,
            "requested_research_mode": requested_mode,
            "research_mode": bundle.research_mode,
            "primary_framework": bundle.primary_framework,
            "auxiliary_frameworks": list(bundle.auxiliary_frameworks),
            "loaded_files": list(bundle.loaded_files),
            "skill_name": "enterprise-fundamental-research-skill",
            "skill_version": PROMPT_VERSION,
            "generated_at": now.isoformat(timespec="seconds"),
            "cninfo_reading": cninfo_reading,
            "reader_profile_id": str(reader_profile.get("id")),
            "analysis_profile_id": profile_id,
            "analysis_profile_max_tokens": int(final_profile.get("max_tokens") or 0),
            "analysis_profile_timeout": int(final_profile.get("timeout") or 0),
            "document_mode": document_mode,
            "snapshot_id": stock_data.get("snapshot_id"),
            "output_char_budget": int(final_profile.get("output_char_budget") or 0),
            **archive_paths,
        }
        Path(archive_paths["archive_report_path"]).write_text(markdown, encoding="utf-8")
        Path(archive_paths["archive_source_log_path"]).write_text(
            json.dumps(
                {
                    "company": stock_name,
                    "ticker": stock_code,
                    "research_mode": bundle.research_mode,
                    "generated_at": now.isoformat(timespec="seconds"),
                    "focus": focus,
                    "cninfo_reading": cninfo_reading,
                    "reader_profile_id": str(reader_profile.get("id")),
                    "analysis_profile_id": profile_id,
                    "document_mode": document_mode,
                    "sources": source_list,
                    "loaded_files": list(bundle.loaded_files),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        if archive_paths.get("archive_model_path"):
            Path(archive_paths["archive_model_path"]).write_text(
                "# DCF 模型归档\n\n" + markdown,
                encoding="utf-8",
            )
        return self.db.save_stock_deep_dive_report({
            "stock_code": stock_code,
            "stock_name": stock_name,
            "report_date": now.date().isoformat(),
            "report_markdown": markdown,
            "report_json": report_json,
            "financial_snapshot": stock_data.get("financial") or {},
            "business_snapshot": {
                "cninfo_cache": cninfo,
                "a_stock_data": {
                    **(stock_data.get("business") or {}),
                    "announcements": stock_data.get("announcements") or {},
                },
            },
            "news_snapshot": {"focus": focus, "announcements": stock_data.get("announcements") or {}},
            "technical_snapshot": {"quote": quote, "a_stock_data_market": stock_data.get("market") or {}},
            "source_list": source_list,
            "model_name": str(profile.get("model") or ""),
            "prompt_version": PROMPT_VERSION,
            "snapshot_id": stock_data.get("snapshot_id"),
        })
