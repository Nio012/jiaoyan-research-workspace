from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable

from advisor.repositories.prompt_log_repository import PromptLogRepository


class PromptLogger:
    def __init__(self, repository: PromptLogRepository):
        self.repository = repository

    @staticmethod
    def input_hash(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def redact(value: str, secret_values: Iterable[str] = ()) -> str:
        text = str(value)
        for secret in sorted({str(item) for item in secret_values if item and len(str(item)) >= 4}, key=len, reverse=True):
            text = text.replace(secret, "[REDACTED]")
        text = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)[^\s,;]+", r"\1[REDACTED]", text)
        text = re.sub(r"\bsk-[A-Za-z0-9._-]{8,}\b", "[REDACTED]", text)
        text = re.sub(r"\bem_[A-Za-z0-9_-]{8,}\b", "[REDACTED]", text)
        text = re.sub(r'(?i)(["\']?(?:api[_-]?key|token)["\']?\s*[:=]\s*["\']?)[^"\'\s,}]+', r"\1[REDACTED]", text)
        return text

    def log(
        self,
        *,
        module_name: str,
        prompt_version: str,
        provider: str,
        model_name: str,
        input_summary: str,
        prompt_text: str,
        response_text: str = "",
        token_usage: dict[str, Any] | None = None,
        response_format: str = "markdown",
        status: str = "completed",
        error_message: str = "",
        secret_values: Iterable[str] = (),
    ) -> dict[str, Any]:
        sanitized_summary = self.redact(input_summary, secret_values)
        sanitized_prompt = self.redact(prompt_text, secret_values)
        sanitized_response = self.redact(response_text, secret_values)
        sanitized_error = self.redact(error_message, secret_values)
        return self.repository.create(
            {
                "module_name": module_name,
                "prompt_version": prompt_version,
                "provider": provider,
                "model_name": model_name,
                "input_hash": self.input_hash(f"{sanitized_summary}\n{sanitized_prompt}"),
                "input_summary": sanitized_summary,
                "prompt_text": sanitized_prompt,
                "response_text": sanitized_response,
                "token_usage": token_usage or {},
                "response_format": response_format,
                "status": status,
                "error_message": sanitized_error,
            }
        )
