from __future__ import annotations

import json
import time
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

from advisor.llm.prompt_logger import PromptLogger
from advisor.llm.codex_cli import is_codex_profile
from advisor.llm.agy_cli import is_agy_profile


class LLMError(RuntimeError):
    pass


class RetriableLLMError(LLMError):
    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


Transport = Callable[[dict[str, Any], str, list[dict[str, str]], str, int], tuple[str, dict[str, Any]]]


def _extract_chat_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if choices:
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    raise LLMError("模型响应缺少 choices.message.content")


def _extract_responses_text(payload: dict[str, Any]) -> str:
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    parts = []
    for output in payload.get("output") or []:
        for content in output.get("content") or []:
            if content.get("type") in {"output_text", "text"}:
                parts.append(str(content.get("text") or ""))
    if parts:
        return "".join(parts)
    raise LLMError("模型响应缺少 output_text")


class LLMClient:
    supports_mock_fallback = False

    def __init__(
        self,
        logger: PromptLogger | None = None,
        timeout: int = 120,
        retries: int = 2,
        transport: Transport | None = None,
    ):
        self.logger = logger
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.transport = transport

    @staticmethod
    def _prompt_text(messages: list[dict[str, str]]) -> str:
        return "\n\n".join(f"[{item.get('role', 'user')}]\n{item.get('content', '')}" for item in messages)

    @staticmethod
    def _mock_text(response_format: str) -> str:
        if response_format == "json":
            return json.dumps({"mode": "mock", "notice": "MOCK 示例输出：未调用真实模型", "facts": [], "inferences": [], "uncertainties": ["未配置模型密钥"]}, ensure_ascii=False)
        return "# MOCK 示例输出\n\n> 未调用真实模型；以下内容仅用于验证系统流程。\n\n## 不确定性\n\n- 未配置模型密钥，无法生成真实研究结论。"

    @staticmethod
    def _chat_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
        normalized = [{"role": str(item.get("role") or "user"), "content": str(item.get("content") or "")} for item in messages]
        if not any(item["role"] == "user" for item in normalized):
            normalized.append({"role": "user", "content": "请根据上述指令完成任务，并直接输出结果。"})
        return normalized

    def _write_log(
        self,
        *,
        module_name: str,
        prompt_version: str,
        provider: str,
        model: str,
        input_summary: str,
        prompt_text: str,
        response_text: str,
        usage: dict[str, Any],
        response_format: str,
        status: str,
        error_message: str,
        api_key: str | None,
    ) -> str | None:
        if not self.logger:
            return None
        item = self.logger.log(
            module_name=module_name,
            prompt_version=prompt_version,
            provider=provider,
            model_name=model,
            input_summary=input_summary,
            prompt_text=prompt_text,
            response_text=response_text,
            token_usage=usage,
            response_format=response_format,
            status=status,
            error_message=error_message,
            secret_values=[api_key] if api_key else [],
        )
        return str(item["id"])

    def complete(
        self,
        profile: dict[str, Any],
        api_key: str | None,
        messages: list[dict[str, str]],
        *,
        module_name: str = "generic",
        prompt_version: str = "unversioned",
        input_summary: str = "",
        response_format: str = "markdown",
        force_mock: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, dict[str, Any]]:
        if response_format not in {"markdown", "json"}:
            raise ValueError("response_format 仅支持 markdown 或 json")
        prompt_text = self._prompt_text(messages)
        configured_provider = str(profile.get("provider_type") or "openai")
        configured_model = str(profile.get("model") or "unknown")
        is_codex = is_codex_profile(profile)
        is_agy = is_agy_profile(profile)
        is_local_cli = is_codex or is_agy
        if is_codex:
            configured_provider = "codex_cli"
        elif is_agy:
            configured_provider = "agy_cli"
        if not is_local_cli and (force_mock or configured_provider == "mock"):
            text = self._mock_text(response_format)
            usage: dict[str, Any] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "mode": "mock"}
            audit_id = self._write_log(
                module_name=module_name,
                prompt_version=prompt_version,
                provider="mock",
                model="mock-research",
                input_summary=input_summary,
                prompt_text=prompt_text,
                response_text=text,
                usage=usage,
                response_format=response_format,
                status="mock_completed",
                error_message="",
                api_key=api_key,
            )
            usage["audit_log_id"] = audit_id
            return text, usage

        if not is_local_cli and not api_key:
            raise LLMError("未配置模型 API Key，请先在「模型设置」保存密钥（系统禁止缺密钥静默降级为 MOCK）")

        timeout = int(profile.get("timeout") or self.timeout)
        error: Exception | None = None
        max_attempts = 1 if is_local_cli else (self.retries + 1)
        for attempt in range(max_attempts):
            try:
                if is_codex:
                    from advisor.llm.codex_cli import complete as codex_complete
                    text, usage = codex_complete(profile, messages, response_format, timeout, cancel_event)
                elif is_agy:
                    from advisor.llm.agy_cli import complete as agy_complete
                    text, usage = agy_complete(profile, messages, response_format, timeout, cancel_event)
                elif self.transport:
                    text, usage = self.transport(profile, api_key, messages, response_format, timeout)
                else:
                    text, usage = self._http_complete(profile, api_key, messages, response_format, timeout)
                if not str(text).strip():
                    raise LLMError("模型返回空内容")
                usage = dict(usage or {})
                usage["mode"] = "real"
                audit_id = self._write_log(
                    module_name=module_name,
                    prompt_version=prompt_version,
                    provider=configured_provider,
                    model=configured_model,
                    input_summary=input_summary,
                    prompt_text=prompt_text,
                    response_text=str(text),
                    usage=usage,
                    response_format=response_format,
                    status="completed",
                    error_message="",
                    api_key=api_key,
                )
                usage["audit_log_id"] = audit_id
                return str(text), usage
            except Exception as exc:
                error = exc
                retryable = (not is_local_cli) and isinstance(
                    exc, (RetriableLLMError, urllib.error.URLError, TimeoutError, ConnectionError)
                )
                if attempt < max_attempts - 1 and retryable:
                    self._write_log(
                        module_name=module_name,
                        prompt_version=prompt_version,
                        provider=configured_provider,
                        model=configured_model,
                        input_summary=input_summary,
                        prompt_text=prompt_text,
                        response_text="",
                        usage={"attempt": attempt + 1},
                        response_format=response_format,
                        status="retry_failed",
                        error_message=str(exc),
                        api_key=api_key,
                    )
                    wait_seconds = 0.2 * (2**attempt)
                    if isinstance(exc, RetriableLLMError) and exc.retry_after is not None:
                        wait_seconds = min(max(0.0, float(exc.retry_after)), 30.0)
                    time.sleep(wait_seconds)
                    continue
                break

        message = str(error or "未知错误")
        self._write_log(
            module_name=module_name,
            prompt_version=prompt_version,
            provider=configured_provider,
            model=configured_model,
            input_summary=input_summary,
            prompt_text=prompt_text,
            response_text="",
            usage={},
            response_format=response_format,
            status="failed",
            error_message=message,
            api_key=api_key,
        )
        raise LLMError(f"模型调用失败: {message}") from error

    def _http_complete(
        self,
        profile: dict[str, Any],
        api_key: str,
        messages: list[dict[str, str]],
        response_format: str,
        timeout: int,
    ) -> tuple[str, dict[str, Any]]:
        style = str(profile.get("api_style") or "openai_chat")
        base = str(profile["base_url"]).rstrip("/")
        if not base.startswith(("https://", "http://")):
            raise LLMError("模型 API 地址必须以 http:// 或 https:// 开头")
        if style == "openai_responses":
            url = f"{base}/responses"
            body: dict[str, Any] = {
                "model": profile["model"],
                "input": [{"role": item["role"], "content": [{"type": "input_text", "text": item["content"]}]} for item in messages],
                "temperature": profile.get("temperature", 0.3),
            }
            max_tokens = int(profile.get("max_tokens", 6000) or 0)
            if max_tokens > 0:
                body["max_output_tokens"] = max_tokens
        else:
            url = f"{base}/chat/completions"
            body = {
                "model": profile["model"],
                "messages": self._chat_messages(messages),
                "temperature": profile.get("temperature", 0.3),
            }
            max_tokens = int(profile.get("max_tokens", 6000) or 0)
            if max_tokens > 0:
                body["max_tokens"] = max_tokens
            if response_format == "json":
                body["response_format"] = {"type": "json_object"}
        request = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            if exc.code == 429 or exc.code >= 500:
                retry_after: float | None = None
                raw_ra = exc.headers.get("Retry-After") if exc.headers else None
                if raw_ra:
                    try:
                        retry_after = float(raw_ra.strip())
                    except ValueError:
                        retry_after = None
                raise RetriableLLMError(f"模型 API 返回 HTTP {exc.code}: {detail}", retry_after=retry_after) from exc
            raise LLMError(f"模型 API 返回 HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RetriableLLMError(f"无法连接模型 API: {exc.reason}") from exc
        text = _extract_responses_text(payload) if style == "openai_responses" else _extract_chat_text(payload)
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        return text, usage
