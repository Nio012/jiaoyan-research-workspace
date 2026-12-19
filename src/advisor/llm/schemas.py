from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass(slots=True)
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class LLMRequest:
    provider: str
    model: str
    messages: list[dict[str, str]]
    temperature: float = 0.3
    max_tokens: int = 6000
    response_format: Literal["markdown", "json"] = "markdown"
    timeout: int = 120
    module_name: str = "generic"
    prompt_version: str = "unversioned"
    force_mock: bool = False


@dataclass(slots=True)
class LLMResponse:
    text: str
    provider: str
    model: str
    mode: Literal["real", "mock"]
    usage: LLMUsage = field(default_factory=LLMUsage)
    audit_log_id: str | None = None
